from flask import request
from flask_restx import Namespace, Resource
from app.domain.models import Vehicle, VehicleData
from app.domain.report_metrics import compute_report, parse_period
from app.presentation.auth_routes import token_required, require_permission, require_valid_subscription
from app.infrastructure.geocoding_service import get_database_geocoding_service
from mongoengine.errors import DoesNotExist
from bson.objectid import ObjectId
from functools import lru_cache
from datetime import datetime, timedelta
import logging
import re
import time

logger = logging.getLogger(__name__)

api = Namespace('reports', description='Vehicle reports operations')

MAX_DAYS_VEHICLE = 7
MAX_DAYS_COMPANY = 31
MAX_GEOCODE_BATCH = 60

# Campos lidos do vehicle_data (nomes dos atributos do model; o Mongo usa os db_field curtos)
_POINT_FIELDS = ('timestamp', 'location', 'ignition', 'moving', 'gps_valid', 'odometer_km')


# ─── helpers ────────────────────────────────────────────────────────────────

def _vehicle_scope(current_user) -> dict:
    """Mesmo escopo da lista de veículos do app: empresa do usuário e, se for
    cliente, apenas os veículos dele."""
    scope = {'visible': True, 'company_id': current_user.company_id}
    if getattr(current_user, 'role', None) == 'customer':
        scope['customer_id'] = current_user.id
    return scope


def _load_points(imei: str, start: datetime, end: datetime) -> list:
    """Lê os pontos do período já no formato do report_metrics (dicts leves via as_pymongo)."""
    cursor = (
        VehicleData.objects(imei=imei, timestamp__gte=start, timestamp__lt=end)
        .only(*_POINT_FIELDS)
        .order_by('timestamp')
        .as_pymongo()
    )
    points = []
    for doc in cursor:
        loc = doc.get('location') or {}
        points.append({
            't': doc.get('timestamp'),
            'lat': loc.get('latitude'),
            'lng': loc.get('longitude'),
            'speed': loc.get('speed'),
            'course': loc.get('course'),
            'alt': loc.get('altitude'),
            'ign': doc.get('ign'),
            'mov': doc.get('mov'),
            'gv': doc.get('gv'),
            'odo': doc.get('odo'),
        })
    return points


# Cache em memória (1 worker) só do resumo por veículo. Períodos já encerrados
# mudam pouco (só chegam pontos em buffer atrasados), então duram mais.
_CACHE: dict = {}
_CACHE_MAX = 1000


def _cache_get(key):
    hit = _CACHE.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    return None


def _cache_put(key, value, ttl: int):
    if len(_CACHE) >= _CACHE_MAX:
        now = time.time()
        for k in [k for k, (exp, _) in _CACHE.items() if exp <= now] or list(_CACHE)[:_CACHE_MAX // 4]:
            _CACHE.pop(k, None)
    _CACHE[key] = (time.time() + ttl, value)


def _cache_ttl(end: datetime) -> int:
    return 1800 if end <= datetime.utcnow() - timedelta(minutes=30) else 60


@lru_cache(maxsize=50000)
def _address_for(lat_r: float, lng_r: float) -> str:
    try:
        return get_database_geocoding_service().get_address_or_fallback(lat_r, lng_r)
    except Exception as e:
        logger.warning(f"Falha no geocoding de {lat_r}, {lng_r}: {e}")
        return f"{lat_r:.6f}, {lng_r:.6f}"


# ─── relatório de um veículo ────────────────────────────────────────────────

@api.route('/vehicles/<id>')
@api.param('id', 'Vehicle identifier')
class VehicleReport(Resource):

    @api.doc('get_vehicle_report',
             params={
                 'start_date': {'type': 'string', 'required': True,
                                'description': 'Início: YYYY-MM-DD (dia no fuso de São Paulo) ou ISO 8601'},
                 'end_date': {'type': 'string', 'required': True,
                              'description': 'Fim: YYYY-MM-DD (inclusivo) ou ISO 8601'},
                 'type': {'type': 'string', 'enum': ['summary', 'detailed', 'stops', 'trips'],
                          'description': "'summary' devolve só o resumo; os demais, tudo"}
             })
    @token_required
    @require_permission('customer', 'read')
    @require_valid_subscription
    def get(self, current_user, id):
        """Relatório de trajetos do veículo (viagens, paradas, métricas e rota)"""
        try:
            # O app pode chamar com o ID do veículo (ObjectId) ou com o IMEI.
            by_object_id = ObjectId.is_valid(id)
            if not by_object_id and not re.fullmatch(r'[A-Za-z0-9]{5,32}', id):
                return {'message': 'Identificador do veículo inválido'}, 400

            start_date = request.args.get('start_date')
            end_date = request.args.get('end_date')
            report_type = request.args.get('type', 'detailed')
            if not start_date or not end_date:
                return {'message': 'start_date e end_date são obrigatórios'}, 400

            start, end = parse_period(start_date, end_date, MAX_DAYS_VEHICLE)
            lookup = {'id': id} if by_object_id else {'IMEI': id}
            vehicle = Vehicle.objects.get(**lookup, **_vehicle_scope(current_user))

            t0 = time.perf_counter()
            points = _load_points(vehicle.IMEI, start, end)
            report = compute_report(points, include_route=report_type != 'summary')
            logger.info(
                "vehicle_report vehicle=%s points=%d used=%d trips=%d stops=%d elapsed_ms=%d",
                id, len(points), report['quality']['points_used'],
                report['summary']['total_trips'], report['summary']['total_stops'],
                (time.perf_counter() - t0) * 1000,
            )

            response = {
                'vehicle_id': str(vehicle.id),
                'plate': vehicle.dsplaca or 'N/A',
                'type': vehicle.tipo,
                'model': vehicle.dsmodelo or None,
                'period': {'start_date': start_date, 'end_date': end_date},
                'summary': report['summary'],
                'quality': report['quality'],
                'route_source': 'history',
                'history_position_count': len(points),
            }
            if report_type != 'summary':
                response['trips'] = report['trips']
                response['stops'] = report['stops']
                response['route_points'] = report['route_points']
            return response, 200

        except DoesNotExist:
            return {'message': 'Veículo não encontrado'}, 404
        except ValueError as e:
            return {'message': f'Período inválido: {e}'}, 400
        except Exception as e:
            logger.error(f"Error generating vehicle report: {e}", exc_info=True)
            return {'message': 'Erro ao gerar relatório do veículo'}, 500


# ─── resumo da frota ────────────────────────────────────────────────────────

@api.route('/summary')
class CompanySummaryReport(Resource):

    @api.doc('get_company_summary',
             params={
                 'start_date': {'type': 'string', 'required': True, 'description': 'YYYY-MM-DD ou ISO 8601'},
                 'end_date': {'type': 'string', 'required': True, 'description': 'YYYY-MM-DD (inclusivo) ou ISO 8601'}
             })
    @token_required
    @require_permission('customer', 'read')
    @require_valid_subscription
    def get(self, current_user):
        """Resumo de trajetos de todos os veículos do usuário no período"""
        try:
            start_date = request.args.get('start_date')
            end_date = request.args.get('end_date')
            if not start_date or not end_date:
                return {'message': 'start_date e end_date são obrigatórios'}, 400

            start, end = parse_period(start_date, end_date, MAX_DAYS_COMPANY)
            ttl = _cache_ttl(end)
            t0 = time.perf_counter()

            vehicles = Vehicle.objects(**_vehicle_scope(current_user)).only(
                'id', 'IMEI', 'dsplaca', 'dsmodelo', 'dsmarca')

            rows = []
            totals = {'distance': 0.0, 'time': 0, 'trips': 0, 'stops': 0, 'idle': 0, 'max_speed': 0.0}
            total_vehicles = 0
            for vehicle in vehicles:
                total_vehicles += 1
                key = (vehicle.IMEI, start, end)
                cached = _cache_get(key)
                if cached is None:
                    points = _load_points(vehicle.IMEI, start, end)
                    cached = {'points': len(points),
                              'summary': compute_report(points, include_route=False)['summary']}
                    _cache_put(key, cached, ttl)
                if cached['points'] == 0:
                    continue

                summary = cached['summary']
                totals['distance'] += summary['total_distance']
                totals['time'] += summary['total_time']
                totals['trips'] += summary['total_trips']
                totals['stops'] += summary['total_stops']
                totals['idle'] += summary['idle_time']
                totals['max_speed'] = max(totals['max_speed'], summary['max_speed'])
                rows.append({
                    'vehicle_id': str(vehicle.id),
                    'plate': vehicle.dsplaca or 'N/A',
                    'model': vehicle.dsmodelo or vehicle.dsmarca or None,
                    'summary': summary,
                })

            rows.sort(key=lambda r: r['summary']['total_distance'], reverse=True)
            logger.info("company_summary vehicles=%d active=%d elapsed_ms=%d",
                        total_vehicles, len(rows), (time.perf_counter() - t0) * 1000)

            return {
                'period': {'start_date': start_date, 'end_date': end_date},
                'summary': {
                    'total_vehicles': total_vehicles,
                    'active_vehicles': len(rows),
                    'total_distance': round(totals['distance'], 2),
                    'total_time': totals['time'],
                    'total_trips': totals['trips'],
                    'total_stops': totals['stops'],
                    'idle_time': totals['idle'],
                    'avg_speed': round(totals['distance'] / (totals['time'] / 3600), 1) if totals['time'] else 0.0,
                    'max_speed': totals['max_speed'],
                },
                'vehicles': rows,
            }, 200

        except ValueError as e:
            return {'message': f'Período inválido: {e}'}, 400
        except Exception as e:
            logger.error(f"Error generating company summary: {e}", exc_info=True)
            return {'message': 'Erro ao gerar resumo da empresa'}, 500


# ─── endereço de uma coordenada (consulta pontual) ──────────────────────────

@api.route('/geocode')
class Geocode(Resource):

    @api.doc('geocode', params={'lat': {'type': 'number', 'required': True},
                                'lng': {'type': 'number', 'required': True}})
    @token_required
    @require_permission('customer', 'read')
    @require_valid_subscription
    def get(self, current_user):
        """Endereço de uma coordenada (o app chama só para viagens, paradas e toque no mapa)"""
        try:
            lat = float(request.args['lat'])
            lng = float(request.args['lng'])
        except (KeyError, ValueError):
            return {'message': 'lat e lng são obrigatórios'}, 400
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            return {'message': 'Coordenadas inválidas'}, 400

        return {'lat': lat, 'lng': lng, 'address': _address_for(round(lat, 4), round(lng, 4))}, 200


@api.route('/geocode/batch')
class GeocodeBatch(Resource):

    @api.doc('geocode_batch', body=None)
    @token_required
    @require_permission('customer', 'read')
    @require_valid_subscription
    def post(self, current_user):
        """Endereços de várias coordenadas em UMA requisição.

        Corpo: {"points": [{"lat": -23.5, "lng": -46.7}, ...]} (máx. 60).
        Resposta: {"addresses": ["Rua ...", ...]} na mesma ordem. Coordenadas
        repetidas (arredondadas em 4 casas) são resolvidas uma vez só.
        """
        payload = request.get_json(silent=True) or {}
        points = payload.get('points')
        if not isinstance(points, list) or not points:
            return {'message': 'points é obrigatório'}, 400
        if len(points) > MAX_GEOCODE_BATCH:
            return {'message': f'máximo de {MAX_GEOCODE_BATCH} pontos por requisição'}, 400

        coords = []
        for item in points:
            try:
                lat = float(item['lat'])
                lng = float(item['lng'])
            except (KeyError, TypeError, ValueError):
                return {'message': 'cada ponto precisa de lat e lng numéricos'}, 400
            if not (-90 <= lat <= 90 and -180 <= lng <= 180):
                return {'message': 'Coordenadas inválidas'}, 400
            coords.append((round(lat, 4), round(lng, 4)))

        resolved = {coord: _address_for(*coord) for coord in dict.fromkeys(coords)}
        return {'addresses': [resolved[coord] for coord in coords]}, 200