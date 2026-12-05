"""Cálculo de relatórios de trajeto a partir de vehicle_data.

Função pura (sem Flask/Mongo), fácil de testar. Entrada: lista de dicts com

    t     datetime do ponto (UTC, naive ou aware)         obrigatório
    lat, lng, speed, course, alt (altitude)
    ign   ignição (True/False/None)         mov   movimento segundo o rastreador
    gv    GPS válido (False = sem fix)      odo   odômetro do equipamento (km)
    hdop, sat

Todos os campos extras são opcionais: documentos antigos (só lat/lng/speed)
continuam funcionando, só que com precisão menor (sem ignição/movimento do
rastreador o cálculo cai para velocidade + distância).
"""
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

UTC = timezone.utc

# ---- Parâmetros (ajuste conforme o perfil da frota) ------------------------
MAX_PLAUSIBLE_SPEED_KMH = 200      # acima disso é salto de GPS
MOVING_SPEED_KMH = 5               # sem sensor: acima disso está em movimento
MOVING_WITH_SENSOR_KMH = 2         # rastreador diz "movimento": basta pouca velocidade
SENSOR_REST_OVERRIDE_KMH = 15      # rastreador diz "parado": só aceita movimento se velocidade clara
STOP_MIN_SECONDS = 180             # parada com motor ligado (ou ignição desconhecida)
IGN_OFF_STOP_MIN_SECONDS = 60      # parada com motor desligado
IGN_OFF_CONFIRM_SECONDS = 60       # ignição "desligada" que não vem do rastreador precisa se confirmar
MIN_TRIP_DISTANCE_KM = 0.1
DATA_GAP_SECONDS = 600             # buraco sem dados encerra a viagem
MAX_REJECTED_STREAK = 3
ODOMETER_MIN_DELTA_KM = 1.0        # odômetro tem resolução de 0,1 km: só vale em trechos maiores
ROUTE_MIN_STEP_M = 15             # só mantém um ponto novo se andou isso desde o último mantido
ROUTE_STOP_MIN_S = 60              # parado por mais que isso: guarda também o ponto de saída
ROUTE_MAX_POINTS = 2500

try:  # fuso do "dia" do usuário
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo('America/Sao_Paulo')
except Exception:  # sem tzdata na máquina: o Brasil não tem horário de verão desde 2019
    LOCAL_TZ = timezone(timedelta(hours=-3))


# ---------------------------------------------------------------------------
# Período
# ---------------------------------------------------------------------------
def _parse_one(value: str, is_end: bool) -> datetime:
    text = value.strip()
    date_only = len(text) == 10
    parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=LOCAL_TZ)
    if date_only and is_end:
        parsed = parsed + timedelta(days=1)   # data final inclusiva: vai até a meia-noite seguinte
    return parsed.astimezone(UTC)


def parse_period(start_date: str, end_date: str, max_days: int) -> Tuple[datetime, datetime]:
    """Converte start/end ('YYYY-MM-DD' ou ISO) em (início, fim) UTC *naive* para a query.

    Datas sem hora são dias no fuso America/Sao_Paulo (o fim é inclusivo).
    Intervalo da query: timestamp >= início e < fim. Levanta ValueError se inválido.
    """
    start = _parse_one(start_date, is_end=False)
    end = _parse_one(end_date, is_end=True)
    if end <= start:
        raise ValueError('end_date deve ser posterior a start_date')
    if end - start > timedelta(days=max_days):
        raise ValueError(f'período máximo de {max_days} dias')
    return start.replace(tzinfo=None), end.replace(tzinfo=None)


def iso_z(value: Optional[datetime]) -> Optional[str]:
    """Datetime (naive = UTC) -> ISO 8601 com 'Z', para o app interpretar o fuso certo."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace('+00:00', 'Z')


# ---------------------------------------------------------------------------
# Geometria
# ---------------------------------------------------------------------------
def haversine_km(a_lat: float, a_lng: float, b_lat: float, b_lng: float) -> float:
    r = math.radians
    d_lat, d_lng = r(b_lat - a_lat), r(b_lng - a_lng)
    h = math.sin(d_lat / 2) ** 2 + math.cos(r(a_lat)) * math.cos(r(b_lat)) * math.sin(d_lng / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


class _P:
    __slots__ = ('t', 'dt', 'lat', 'lng', 'speed', 'course', 'alt', 'ign', 'mov', 'odo')

    def __init__(self, t, dt, lat, lng, speed, course, alt, ign, mov, odo):
        self.t, self.dt, self.lat, self.lng = t, dt, lat, lng
        self.speed, self.course, self.alt, self.ign, self.mov, self.odo = speed, course, alt, ign, mov, odo


def _num(value) -> Optional[float]:
    if value is None or value == '':
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _path_km(points: List[_P]) -> float:
    return sum(haversine_km(points[i - 1].lat, points[i - 1].lng, points[i].lat, points[i].lng)
               for i in range(1, len(points)))


# ---------------------------------------------------------------------------
# Limpeza
# ---------------------------------------------------------------------------
def _prepare(raw: List[Dict[str, Any]]) -> Tuple[List[_P], Dict[str, int]]:
    stats = {'dropped_no_fix': 0, 'dropped_invalid': 0, 'dropped_duplicates': 0, 'dropped_jumps': 0}
    candidates = []
    for item in raw:
        t = item.get('t')
        if not isinstance(t, datetime):
            stats['dropped_invalid'] += 1
            continue
        lat, lng = _num(item.get('lat')), _num(item.get('lng'))
        if lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180) or (lat == 0 and lng == 0):
            stats['dropped_invalid'] += 1
            continue
        if item.get('gv') is False:      # sem fix: a posição é a última conhecida repetida
            stats['dropped_no_fix'] += 1
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=UTC)
        candidates.append((t, lat, lng, item))
    candidates.sort(key=lambda c: c[0])

    kept: List[_P] = []
    rejected = 0
    for t, lat, lng, item in candidates:
        epoch = t.timestamp()
        if kept:
            last = kept[-1]
            seconds = epoch - last.t
            if seconds <= 0:
                stats['dropped_duplicates'] += 1
                continue
            kmh = haversine_km(last.lat, last.lng, lat, lng) / (seconds / 3600)
            if kmh > MAX_PLAUSIBLE_SPEED_KMH and rejected < MAX_REJECTED_STREAK:
                rejected += 1
                stats['dropped_jumps'] += 1
                continue
            rejected = 0
        speed = _num(item.get('speed'))
        if speed is not None and not (0 <= speed <= MAX_PLAUSIBLE_SPEED_KMH):
            speed = None
        if speed is None and kept:      # velocidade derivada do deslocamento
            last = kept[-1]
            seconds = epoch - last.t
            if 3 <= seconds <= DATA_GAP_SECONDS:
                derived = haversine_km(last.lat, last.lng, lat, lng) / (seconds / 3600)
                speed = derived if derived <= MAX_PLAUSIBLE_SPEED_KMH else None
        kept.append(_P(epoch, t, lat, lng, speed if speed is not None else 0.0,
                       _num(item.get('course')), _num(item.get('alt')), item.get('ign'), item.get('mov'),
                       _num(item.get('odo'))))
    return kept, stats


def _is_moving(p: _P) -> bool:
    if p.mov is False:                   # o próprio rastreador diz que está parado
        return p.speed >= SENSOR_REST_OVERRIDE_KMH
    if p.mov is True:
        return p.speed >= MOVING_WITH_SENSOR_KMH
    return p.speed >= MOVING_SPEED_KMH


# ---------------------------------------------------------------------------
# Rota para o mapa
# ---------------------------------------------------------------------------
def _downsample(points: List[_P]) -> List[_P]:
    """Reduz os pontos para o mapa e a lista de posições.

    Regras (as mesmas de antes): primeiro e último ponto, ponto novo quando andou
    pelo menos ROUTE_MIN_STEP_M desde o último mantido e ponto quando a ignição muda.
    Mudança: parado no mesmo lugar não repete ponto a cada minuto. O trecho parado
    vira só a chegada (já mantida) e, se durou mais que ROUTE_STOP_MIN_S, o último
    ponto antes de sair, para a lista mostrar a hora de chegada e a de saída.
    Isso afeta só o que é mostrado: viagens, paradas e métricas usam os pontos
    completos e não mudam.
    """
    if len(points) <= 2:
        return list(points)
    kept = [points[0]]
    last_still: Optional[_P] = None   # último ponto parado ignorado desde o último mantido
    for p in points[1:-1]:
        last = kept[-1]
        moved_m = haversine_km(last.lat, last.lng, p.lat, p.lng) * 1000
        ign_changed = p.ign is not None and p.ign != last.ign
        if moved_m >= ROUTE_MIN_STEP_M or ign_changed:
            if last_still is not None and last_still.t - last.t >= ROUTE_STOP_MIN_S:
                kept.append(last_still)
            kept.append(p)
            last_still = None
        else:
            last_still = p
    kept.append(points[-1])
    if len(kept) > ROUTE_MAX_POINTS:
        step = len(kept) / ROUTE_MAX_POINTS
        sampled = [kept[int(i * step)] for i in range(ROUTE_MAX_POINTS)]
        sampled[-1] = kept[-1]
        kept = sampled
    return kept


def _route_item(p: _P) -> Dict[str, Any]:
    item = {'latitude': p.lat, 'longitude': p.lng, 'speed': round(p.speed, 1), 'timestamp': iso_z(p.dt)}
    if p.course is not None:
        item['course'] = p.course
    if p.alt is not None:
        item['altitude'] = p.alt
    if p.ign is not None:
        item['ignition'] = bool(p.ign)
    return item


# ---------------------------------------------------------------------------
# Relatório
# ---------------------------------------------------------------------------
def compute_report(raw: List[Dict[str, Any]], include_route: bool = True) -> Dict[str, Any]:
    pts, stats = _prepare(raw)
    n = len(pts)
    moving = [_is_moving(p) for p in pts]

    # --- viagens -----------------------------------------------------------
    spans: List[Tuple[int, int]] = []
    start: Optional[int] = None
    last_moving = -1
    for i, p in enumerate(pts):
        gap = p.t - pts[i - 1].t if i else 0
        if start is not None and gap > DATA_GAP_SECONDS:
            spans.append((start, last_moving))
            start = None
        if moving[i]:
            if start is None:
                start = i - 1 if (i and gap <= DATA_GAP_SECONDS) else i
            last_moving = i
        elif start is not None:
            idle = p.t - pts[last_moving].t
            # Ignição desligada encerra a viagem na hora quando vem do próprio
            # rastreador (mov presente); senão exige alguns segundos de confirmação.
            ign_off_end = p.ign is False and (p.mov is not None or idle >= IGN_OFF_CONFIRM_SECONDS)
            if ign_off_end or idle >= STOP_MIN_SECONDS:
                spans.append((start, last_moving))
                start = None
    if start is not None:
        spans.append((start, last_moving))

    trips: List[Dict[str, Any]] = []
    for a, b in spans:
        seg = pts[a:b + 1]
        gps_km = _path_km(seg)
        duration = pts[b].t - pts[a].t
        if gps_km < MIN_TRIP_DISTANCE_KM or duration <= 0:
            continue
        distance, source = gps_km, 'gps'
        odos = [p.odo for p in seg if p.odo is not None]
        if len(odos) >= 2:
            delta = odos[-1] - odos[0]
            if delta >= ODOMETER_MIN_DELTA_KM and 0.9 * gps_km <= delta <= 1.6 * gps_km + 0.3:
                distance, source = delta, 'odometer'
        trip = {
            'start': {'timestamp': iso_z(pts[a].dt), 'lat': pts[a].lat, 'lng': pts[a].lng},
            'end': {'timestamp': iso_z(pts[b].dt), 'lat': pts[b].lat, 'lng': pts[b].lng},
            'distance': round(distance, 3),
            'distance_source': source,
            'duration': int(duration),
            'avg_speed': round(distance / (duration / 3600), 1),
            'max_speed': round(max(p.speed for p in seg), 1),
        }
        if include_route:
            trip['route_points'] = [_route_item(p) for p in _downsample(seg)]
        trips.append({'_a': a, '_b': b, **trip})

    # --- paradas (intervalos entre viagens) -----------------------------------
    stops: List[Dict[str, Any]] = []
    idle_time = 0
    if n > 1:
        bounds = [(trips[k - 1]['_b'] if k else 0, trips[k]['_a'] if k < len(trips) else n - 1)
                  for k in range(len(trips) + 1)]
        for k, (a, b) in enumerate(bounds):
            if b <= a:
                continue
            seconds = pts[b].t - pts[a].t
            window = pts[a:b + 1] if k == 0 else pts[a + 1:b + 1]
            states = [p.ign for p in window if p.ign is not None]
            ignition = (sum(1 for s in states if s) >= len(states) / 2) if states else None
            minimum = IGN_OFF_STOP_MIN_SECONDS if ignition is False else STOP_MIN_SECONDS
            if seconds < minimum:
                continue
            stop = {'start': iso_z(pts[a].dt), 'end': iso_z(pts[b].dt), 'duration': int(seconds),
                    'lat': pts[a].lat, 'lng': pts[a].lng}
            if ignition is not None:
                stop['ignition'] = ignition
                if ignition:
                    idle_time += int(seconds)
            stops.append(stop)

    total_distance = sum(t['distance'] for t in trips)
    total_time = sum(t['duration'] for t in trips)
    for t in trips:
        t.pop('_a'), t.pop('_b')

    with_ign = sum(1 for p in pts if p.ign is not None)
    with_mov = sum(1 for p in pts if p.mov is not None)
    report: Dict[str, Any] = {
        'summary': {
            'total_distance': round(total_distance, 2),
            'total_time': total_time,
            'total_trips': len(trips),
            'total_stops': len(stops),
            'avg_speed': round(total_distance / (total_time / 3600), 1) if total_time else 0.0,
            'max_speed': round(max((t['max_speed'] for t in trips), default=0.0), 1),
            'idle_time': idle_time,
        },
        'trips': trips,
        'stops': stops,
        'quality': {
            'points_raw': len(raw),
            'points_used': n,
            **stats,
            'ignition_coverage': round(with_ign / n, 2) if n else 0.0,
            'device_motion_coverage': round(with_mov / n, 2) if n else 0.0,
            'trips_by_odometer': sum(1 for t in trips if t['distance_source'] == 'odometer'),
        },
    }
    if include_route:
        report['route_points'] = [_route_item(p) for p in _downsample(pts)]
    return report