from flask import request
from flask_restx import Namespace, Resource, fields
from app.domain.models import Customer, Document
from app.presentation.auth_routes import token_required, customer_token_required, require_permission, generate_temporary_password
from app.infrastructure.contract_generator import generate_customer_contract
from app.infrastructure.firebase_storage import FirebaseStorage
from app.infrastructure.redis_cache import vehicle_cache
from mongoengine.errors import NotUniqueError, ValidationError, DoesNotExist
import logging
from bson.objectid import ObjectId
from datetime import datetime
import os
import re

logger = logging.getLogger(__name__)

api = Namespace('customers', description='Customer operations')

# Funções auxiliares de validação
def validate_email(email):
    """Valida formato de email"""
    email_pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return re.match(email_pattern, email) is not None

def validate_cpf(cpf):
    """Valida e limpa CPF"""
    cpf_clean = re.sub(r'\D', '', cpf)
    return cpf_clean if len(cpf_clean) == 11 else None

def validate_state(state):
    """Valida sigla de estado"""
    state_pattern = r'^[A-Z]{2}$'
    return re.match(state_pattern, state.upper()) is not None

def validate_cep(cep):
    """Valida e limpa CEP"""
    cep_clean = re.sub(r'\D', '', cep)
    return cep_clean if len(cep_clean) == 8 else None

# Customer Model for Swagger
customer_model = api.model('Customer', {
    'id': fields.String(readonly=True, description='Customer unique identifier'),
    'name': fields.String(required=True, description='Nome completo do cliente'),
    'email': fields.String(required=True, description='Email do cliente'),
    'document': fields.String(required=True, description='CPF do cliente (11 dígitos)'),
    'phone': fields.String(required=True, description='Telefone do cliente'),
    'password': fields.String(required=True, description='Senha do cliente (mínimo 6 caracteres)'),
    'street': fields.String(required=True, description='Rua/Logradouro'),
    'number': fields.String(required=True, description='Número'),
    'complement': fields.String(description='Complemento'),
    'district': fields.String(required=True, description='Bairro'),
    'city': fields.String(required=True, description='Cidade'),
    'state': fields.String(required=True, description='Estado (sigla)'),
    'postal_code': fields.String(required=True, description='CEP'),
    'status': fields.String(readonly=True, description='Status do cliente (gerado automaticamente como active)'),
    'created_at': fields.DateTime(readonly=True),
    'updated_at': fields.DateTime(readonly=True)
})

customer_update_model = api.model('CustomerUpdate', {
    'name': fields.String(description='Nome completo do cliente'),
    'email': fields.String(description='Email do cliente'),
    'phone': fields.String(description='Telefone do cliente'),
    'street': fields.String(description='Rua/Logradouro'),
    'number': fields.String(description='Número'),
    'complement': fields.String(description='Complemento'),
    'district': fields.String(description='Bairro'),
    'city': fields.String(description='Cidade'),
    'state': fields.String(description='Estado (sigla)'),
    'postal_code': fields.String(description='CEP'),
    'status': fields.String(description='Status do cliente', enum=['active', 'inactive'])
})


pagination_model = api.model('PaginatedCustomers', {
    'customers': fields.List(fields.Nested(customer_model)),
    'total': fields.Integer(description='Total de clientes'),
    'page': fields.Integer(description='Página atual'),
    'per_page': fields.Integer(description='Itens por página'),
    'total_pages': fields.Integer(description='Total de páginas')
})

@api.route('')
class CustomerList(Resource):
    
    @api.doc('list_customers',
             params={
                 'page': {'type': 'integer', 'default': 1},
                 'per_page': {'type': 'integer', 'default': 10},
                 'email': {'type': 'string', 'description': 'Filtrar por email'},
                 'document': {'type': 'string', 'description': 'Filtrar por CPF'},
                 'name': {'type': 'string', 'description': 'Filtrar por nome (parcial)'},
                 'city': {'type': 'string', 'description': 'Filtrar por cidade'},
                 'state': {'type': 'string', 'description': 'Filtrar por estado'},
                 'status': {'type': 'string', 'enum': ['active', 'inactive']}
             })
    @api.marshal_with(pagination_model)
    @token_required
    @require_permission('customer', 'read')
    def get(self, current_user):
        """Listar clientes com paginação e filtros"""
        try:
            page = max(1, int(request.args.get('page', 1)))
            per_page = max(1, min(100, int(request.args.get('per_page', 10))))
            
            # Build query with multi-tenant isolation (admins can see all companies)
            query = {'visible': True}
            if current_user.role != 'admin':
                query['company_id'] = current_user.company_id
            
            # Filters
            if request.args.get('email'):
                query['email'] = {'$regex': request.args.get('email'), '$options': 'i'}
            
            if request.args.get('document'):
                document = validate_cpf(request.args.get('document'))
                if document:
                    query['document'] = document
            
            if request.args.get('name'):
                query['name'] = {'$regex': request.args.get('name'), '$options': 'i'}
            
            if request.args.get('city'):
                query['city'] = {'$regex': request.args.get('city'), '$options': 'i'}
            
            if request.args.get('state'):
                query['state'] = request.args.get('state').upper()
            
            if request.args.get('status'):
                query['status'] = request.args.get('status')
            
            # Execute query
            total = Customer.objects(**query).count()
            total_pages = (total + per_page - 1) // per_page
            customers = Customer.objects(**query).order_by('name').skip(
                (page - 1) * per_page).limit(per_page)
            
            return {
                'customers': [c.to_dict() for c in customers],
                'total': total,
                'page': page,
                'per_page': per_page,
                'total_pages': total_pages
            }, 200
            
        except Exception as e:
            logger.error(f"Error listing customers: {str(e)}")
            return {'message': 'Erro ao listar clientes'}, 500
    
    @api.doc('create_customer')
    @api.expect(customer_model)
    @token_required
    @require_permission('customer', 'write')
    def post(self, current_user):
        """Criar novo cliente"""
        try:
            data = request.get_json()
            if not data:
                return {'message': 'Dados não fornecidos'}, 400
            
            # Validate required fields
            required_fields = ['name', 'email', 'document', 'phone',
                             'street', 'number', 'district', 'city', 'state', 'postal_code']
            for field in required_fields:
                if field not in data or not data[field]:
                    return {'message': f'Campo {field} é obrigatório'}, 400
            
            # Validate document (CPF)
            document = validate_cpf(data['document'])
            if not document:
                return {'message': 'CPF inválido - deve ter 11 dígitos'}, 400
            
            # Validate email format
            if not validate_email(data['email']):
                return {'message': 'Formato de email inválido'}, 400
                
            # Validate state (2 letters)
            if not validate_state(data['state']):
                return {'message': 'Estado inválido. Use a sigla com 2 letras'}, 400
            
            # Validate CEP
            postal_code = validate_cep(data['postal_code'])
            if not postal_code:
                return {'message': 'CEP inválido - deve ter 8 dígitos'}, 400
            
            # Check for existing customer before creating
            existing_email = Customer.objects(email=data['email'].lower()).first()
            if existing_email:
                logger.warning(f"Attempt to create customer with duplicate email: {data['email']}")
                return {'message': f'Email {data["email"]} já está cadastrado'}, 409
            
            existing_document = Customer.objects(document=document).first()
            if existing_document:
                logger.warning(f"Attempt to create customer with duplicate CPF: {document}")
                return {'message': f'CPF {data["document"]} já está cadastrado'}, 409
            
            try:
                customer = Customer(
                    name=data['name'],
                    email=data['email'].lower(),
                    document=document,
                    phone=data['phone'],
                    street=data['street'],
                    number=data['number'],
                    complement=data.get('complement'),
                    district=data['district'],
                    city=data['city'],
                    state=data['state'].upper(),
                    postal_code=postal_code,
                    status='active',  # Status gerado automaticamente como active
                    company_id=current_user.company_id,
                    created_by=current_user,
                    updated_by=current_user
                )
                # Gerar senha temporária
                temporary_password = generate_temporary_password()

                customer.set_password(temporary_password)  # Hash da senha
                customer.save()

                from app.infrastructure.email_service import EmailService
                from app.application.link_token_service import LinkTokenService

                # Gerar contrato de prestação de serviços e salvar no Firebase
                contract_document = None
                contract_path = None
                try:
                    contract_path = generate_customer_contract(customer)

                    storage = FirebaseStorage()
                    filename = os.path.basename(contract_path)
                    with open(contract_path, 'rb') as contract_file:
                        contract_file.filename = filename
                        contract_url = storage.save_file(contract_file)

                    contract_document = Document(
                        url=contract_url,
                        customer_id=customer,
                        status='active',
                        visible=True
                    )
                    contract_document.save()
                    logger.info(f"Contrato gerado e enviado ao Firebase para o cliente: {customer.email}")
                except Exception as e:
                    logger.error(f"Erro ao gerar/enviar contrato para o cliente {customer.email}: {str(e)}")
                finally:
                    if contract_path and os.path.exists(contract_path):
                        os.remove(contract_path)

                # Enviar email de boas-vindas com o link de assinatura do contrato
                if contract_document:
                    signature_token = LinkTokenService.create_link_token(
                        customer.id, 'document_signature', resource_id=str(contract_document.id))
                    if EmailService.send_welcome_signature_email(customer.email, customer.name, signature_token):
                        logger.warning(f"Email de boas vindas com link de assinatura enviado para: {customer.email}")
                    else:
                        logger.warning(f"erro no envio do email de boas vindas: {customer.email}")
                else:
                    # Contrato não pôde ser gerado: manter o fluxo antigo (senha temporária) para não deixar o cliente sem acesso
                    if EmailService.send_welcome_email(customer.email, customer.name, temporary_password):
                        logger.warning(f"Email de boas vindas enviado para: {customer.email}")
                    else:
                        logger.warning(f"erro no envio no email: {customer.email}")

                logger.info(f"Cliente criado com sucesso: {customer.email}")
                return customer.to_dict(), 201
                
            except NotUniqueError as e:
                error_msg = str(e)
                logger.error(f"NotUniqueError creating customer: {error_msg}")
                
                if 'email' in error_msg.lower():
                    return {'message': f'Email {data["email"]} já está cadastrado'}, 409
                elif 'document' in error_msg.lower():
                    return {'message': f'CPF {data["document"]} já está cadastrado'}, 409
                else:
                    # Log full error for debugging
                    logger.error(f"Unexpected unique constraint violation: {error_msg}")
                    return {'message': 'Dados duplicados no sistema. Verifique email e CPF.'}, 409
                
        except Exception as e:
            logger.error(f"Error creating customer: {str(e)}")
            return {'message': 'Erro ao criar cliente'}, 500

@api.route('/<id>')
@api.param('id', 'Customer identifier')
class CustomerResource(Resource):
    
    @api.doc('get_customer')
    @api.marshal_with(customer_model)
    @token_required
    @require_permission('customer', 'read')
    def get(self, current_user, id):
        """Obter cliente específico"""
        try:
            if not ObjectId.is_valid(id):
                return {'message': 'ID do cliente inválido'}, 400
            
            # Build query with multi-tenant isolation (admins can see all companies)
            query = {'id': id, 'visible': True}
            if current_user.role != 'admin':
                query['company_id'] = current_user.company_id
            
            customer = Customer.objects.get(**query)
            return customer.to_dict(), 200
            
        except DoesNotExist:
            return {'message': 'Cliente não encontrado'}, 404
        except Exception as e:
            logger.error(f"Error getting customer: {str(e)}")
            return {'message': 'Erro ao buscar cliente'}, 500
    
    @api.doc('update_customer')
    @api.expect(customer_update_model)
    @token_required
    @require_permission('customer', 'update')
    def put(self, current_user, id):
        """Atualizar cliente"""
        try:
            if not ObjectId.is_valid(id):
                return {'message': 'ID do cliente inválido'}, 400
            
            # Build query with multi-tenant isolation (admins can see all companies)
            query = {'id': id, 'visible': True}
            if current_user.role != 'admin':
                query['company_id'] = current_user.company_id
            
            customer = Customer.objects.get(**query)
            data = request.get_json()
            
            # Update fields
            if 'name' in data:
                customer.name = data['name']
            
            if 'email' in data:
                if not validate_email(data['email']):
                    return {'message': 'Formato de email inválido'}, 400
                # Check if email is already in use
                existing = Customer.objects(email=data['email'].lower(), id__ne=id).first()
                if existing:
                    return {'message': 'Email já está em uso'}, 409
                customer.email = data['email'].lower()
            
            if 'phone' in data:
                customer.phone = data['phone']
            
            # Address fields
            if 'street' in data:
                customer.street = data['street']
            
            if 'number' in data:
                customer.number = data['number']
            
            if 'complement' in data:
                customer.complement = data['complement']
            
            if 'district' in data:
                customer.district = data['district']
            
            if 'city' in data:
                customer.city = data['city']
            
            if 'state' in data:
                if not validate_state(data['state']):
                    return {'message': 'Estado inválido. Use a sigla com 2 letras'}, 400
                customer.state = data['state'].upper()
            
            if 'postal_code' in data:
                postal_code = validate_cep(data['postal_code'])
                if not postal_code:
                    return {'message': 'CEP inválido - deve ter 8 dígitos'}, 400
                customer.postal_code = postal_code
            
            if 'status' in data:
                customer.status = data['status']
            
            customer.updated_by = current_user
            customer.save()
            
            return customer.to_dict(), 200
            
        except DoesNotExist:
            return {'message': 'Cliente não encontrado'}, 404
        except Exception as e:
            logger.error(f"Error updating customer: {str(e)}")
            return {'message': 'Erro ao atualizar cliente'}, 500
    
    @api.doc('delete_customer')
    @token_required
    @require_permission('customer', 'delete')
    def delete(self, current_user, id):
        """Deletar cliente (soft delete)"""
        try:
            if not ObjectId.is_valid(id):
                return {'message': 'ID do cliente inválido'}, 400
            
            customer = Customer.objects.get(id=id, visible=True)
            customer.visible = False
            customer.status = 'inactive'
            customer.updated_by = current_user.id
            customer.save()
            
            return {'message': 'Cliente deletado com sucesso'}, 200
            
        except DoesNotExist:
            return {'message': 'Cliente não encontrado'}, 404
        except Exception as e:
            logger.error(f"Error deleting customer: {str(e)}")
            return {'message': 'Erro ao deletar cliente'}, 500


@api.route('/<id>/signature')
@api.param('id', 'Customer identifier')
class CustomerSignature(Resource):
    signature_model = api.model(
        'CustomerSignature', {
            'signature':
            fields.String(required=True, description='URL/base64 da assinatura do cliente'),
            'rubric':
            fields.String(required=True, description='URL/base64 da rubrica do cliente'),
            'signatureDoc':
            fields.String(required=True, description='Imagem (base64) da assinatura usada nos documentos'),
            'rubricDoc':
            fields.String(required=True, description='Imagem (base64) da rubrica usada nos documentos'),
            'type_font':
            fields.String(required=True, description='Fonte utilizada na assinatura')
        })

    @api.doc('update_customer_signature',
             responses={
                 200: 'Success',
                 400: 'Dados inválidos',
                 401: 'Não autenticado',
                 403: 'Não autorizado',
                 404: 'Cliente não encontrado',
                 500: 'Erro interno do servidor'
             })
    @api.expect(signature_model)
    @customer_token_required
    def post(self, current_customer, id):
        """Update customer signature."""
        try:
            if not ObjectId.is_valid(id):
                return {'message': 'ID do cliente inválido'}, 400

            customer = Customer.objects.get(id=id)

            # Only allow customers to update their own signature or admins
            if str(current_customer.id) != str(
                    id) and current_customer.role != 'admin':
                return {'message': 'Não autorizado'}, 403

            data = request.get_json()
            if not data or 'signature' not in data:
                return {'message': 'URL da assinatura não fornecida'}, 400

            if not data or 'rubric' not in data:
                return {'message': 'URL da rubrica não fornecida'}, 400

            if not data or 'signatureDoc' not in data:
                return {'message': 'URL da assinaturaDoc não fornecida'}, 400

            if not data or 'rubricDoc' not in data:
                return {'message': 'URL da rubricaDoc não fornecida'}, 400

            if not data or 'type_font' not in data:
                return {'message': 'Font não fornecida'}, 400

            customer.signature = data['signature']
            customer.rubric = data['rubric']
            customer.signatureDoc = data['signatureDoc']
            customer.rubricDoc = data['rubricDoc']
            customer.type_font = data['type_font']
            customer.save()

            return {'message': 'Assinatura atualizada com sucesso'}, 200

        except DoesNotExist:
            return {'message': 'Cliente não encontrado'}, 404
        except Exception as e:
            logger.error(f"Error updating customer signature: {str(e)}")
            return {'message': 'Erro ao atualizar assinatura'}, 500


@api.route('/notification-settings')
class CustomerNotificationSettings(Resource):

    @api.doc('get_customer_notification_settings',
             responses={
                 200: 'Success',
                 401: 'Não autenticado',
                 404: 'Cliente não encontrado',
                 500: 'Erro interno do servidor'
             })
    @customer_token_required
    def get(self, current_customer):
        """Obter configuração de notificações push do cliente (ignição / bloqueio-desbloqueio)"""
        try:
            return {
                'fl_notification_ignicao_enabled': current_customer.fl_notification_ignicao_enabled,
                'fl_notification_command_enabled': current_customer.fl_notification_command_enabled
            }, 200

        except Exception as e:
            logger.error(f"Error getting customer notification settings: {str(e)}")
            return {'message': 'Erro ao buscar configuração de notificações'}, 500


@api.route('/notification-settings/ignicao')
class CustomerNotificationIgnicaoToggle(Resource):
    toggle_model = api.model(
        'CustomerNotificationIgnicaoToggle', {
            'enabled':
            fields.Boolean(required=True, description='Habilita/desabilita notificação push de ignição')
        })

    @api.doc('toggle_customer_notification_ignicao',
             responses={
                 200: 'Success',
                 400: 'Dados inválidos',
                 401: 'Não autenticado',
                 404: 'Cliente não encontrado',
                 500: 'Erro interno do servidor'
             })
    @api.expect(toggle_model)
    @customer_token_required
    def put(self, current_customer):
        """Habilitar/desabilitar notificação push de ignição"""
        try:
            data = request.get_json()
            if not data or 'enabled' not in data:
                return {'message': 'Campo enabled é obrigatório'}, 400

            if not isinstance(data['enabled'], bool):
                return {'message': 'enabled deve ser um booleano'}, 400

            current_customer.fl_notification_ignicao_enabled = data['enabled']
            current_customer.save()
            vehicle_cache.set_customer(str(current_customer.id), current_customer)

            return {
                'message': 'Notificação de ignição atualizada com sucesso',
                'fl_notification_ignicao_enabled': current_customer.fl_notification_ignicao_enabled
            }, 200

        except Exception as e:
            logger.error(f"Error toggling customer ignicao notification: {str(e)}")
            return {'message': 'Erro ao atualizar notificação de ignição'}, 500


@api.route('/notification-settings/command')
class CustomerNotificationCommandToggle(Resource):
    toggle_model = api.model(
        'CustomerNotificationCommandToggle', {
            'enabled':
            fields.Boolean(required=True, description='Habilita/desabilita notificação push de comando (bloqueio/desbloqueio)')
        })

    @api.doc('toggle_customer_notification_command',
             responses={
                 200: 'Success',
                 400: 'Dados inválidos',
                 401: 'Não autenticado',
                 404: 'Cliente não encontrado',
                 500: 'Erro interno do servidor'
             })
    @api.expect(toggle_model)
    @customer_token_required
    def put(self, current_customer):
        """Habilitar/desabilitar notificação push de comando (bloqueio/desbloqueio)"""
        try:
            data = request.get_json()
            if not data or 'enabled' not in data:
                return {'message': 'Campo enabled é obrigatório'}, 400

            if not isinstance(data['enabled'], bool):
                return {'message': 'enabled deve ser um booleano'}, 400

            current_customer.fl_notification_command_enabled = data['enabled']
            current_customer.save()
            vehicle_cache.set_customer(str(current_customer.id), current_customer)

            return {
                'message': 'Notificação de comando atualizada com sucesso',
                'fl_notification_command_enabled': current_customer.fl_notification_command_enabled
            }, 200

        except Exception as e:
            logger.error(f"Error toggling customer command notification: {str(e)}")
            return {'message': 'Erro ao atualizar notificação de comando'}, 500



@api.route('/notification-settings/nivel')
class CustomerNotificationCommandToggle(Resource):
    toggle_model = api.model(
        'CustomerNotificationCommandToggle', {
            'nivel':
            fields.Integer(required=True, description='Escolhe o nivel do alerta quando o veiculo esta bloqueado e a igmição on')
        })

    @api.doc('toggle_customer_notification_nivel',
             responses={
                 200: 'Success',
                 400: 'Dados inválidos',
                 401: 'Não autenticado',
                 404: 'Cliente não encontrado',
                 500: 'Erro interno do servidor'
             })
    @api.expect(toggle_model)
    @customer_token_required
    def put(self, current_customer):
        """Define o nivel (1,2 e 3) do audio do alerta de bloqueio com a ignição on """
        try:
            data = request.get_json()
            if not data or 'nivel' not in data:
                return {'message': 'Campo nivel é obrigatório'}, 400

            if not isinstance(data['nivel'], int):
                return {'message': 'nivel deve ser um inteiro'}, 400

            current_customer.notification_nivel_alert = data['nivel']

            current_customer.save()
            vehicle_cache.set_customer(str(current_customer.id), current_customer)

            return {
                'message': 'Nivel atualizada com sucesso',
                'notification_nivel_alert': current_customer.notification_nivel_alert
            }, 200

        except Exception as e:
            logger.error(f"Error toggling customer command notification: {str(e)}")
            return {'message': 'Erro ao atualizar notificação de comando'}, 500


@api.route('/search')
class CustomerSearch(Resource):
    
    @api.doc('search_customers',
             params={
                 'q': {'type': 'string', 'required': True, 
                       'description': 'Termo de busca (CPF, email ou nome)'},
                 'page': {'type': 'integer', 'default': 1},
                 'per_page': {'type': 'integer', 'default': 10}
             })
    @api.marshal_with(pagination_model)
    @token_required
    @require_permission('customer', 'read')
    def get(self, current_user):
        """Buscar clientes por CPF, email ou nome"""
        try:
            search_term = request.args.get('q')
            if not search_term:
                return {'message': 'Termo de busca é obrigatório'}, 400
            
            page = max(1, int(request.args.get('page', 1)))
            per_page = max(1, min(100, int(request.args.get('per_page', 10))))
            
            # Build search conditions
            search_conditions = []
            
            # Search by email
            search_conditions.append({
                'email': {'$regex': re.escape(search_term), '$options': 'i'}
            })
            
            # Search by name
            search_conditions.append({
                'name': {'$regex': re.escape(search_term), '$options': 'i'}
            })
            
            # Search by document (remove non-digits)
            document_cleaned = re.sub(r'\D', '', search_term)
            if document_cleaned:
                search_conditions.append({'document': document_cleaned})
            
            # Build query
            query = Customer.objects(visible=True).filter(__raw__={'$or': search_conditions})
            
            total = query.count()
            total_pages = (total + per_page - 1) // per_page
            customers = query.order_by('name').skip((page - 1) * per_page).limit(per_page)
            
            return {
                'customers': [c.to_dict() for c in customers],
                'total': total,
                'page': page,
                'per_page': per_page,
                'total_pages': total_pages
            }, 200
            
        except Exception as e:
            logger.error(f"Error searching customers: {str(e)}")
            return {'message': 'Erro ao buscar clientes'}, 500

@api.route('/by-document/<document>')
@api.param('document', 'Customer CPF')
class CustomerByDocument(Resource):
    
    @api.doc('get_customer_by_document')
    @api.marshal_with(customer_model)
    @token_required
    @require_permission('customer', 'read')
    def get(self, current_user, document):
        """Buscar cliente por CPF"""
        try:
            # Clean document (remove non-digits)
            document_cleaned = validate_cpf(document)
            if not document_cleaned:
                return {'message': 'CPF inválido - deve ter 11 dígitos'}, 400
            
            customer = Customer.objects.get(document=document_cleaned, visible=True)
            return customer.to_dict(), 200
            
        except DoesNotExist:
            return {'message': 'Cliente não encontrado'}, 404
        except Exception as e:
            logger.error(f"Error getting customer by document: {str(e)}")
            return {'message': 'Erro ao buscar cliente'}, 500

@api.route('/stats')
class CustomerStats(Resource):
    
    @api.doc('get_customer_stats')
    @token_required
    @require_permission('customer', 'read')
    def get(self, current_user):
        """Obter estatísticas dos clientes"""
        try:
            total_customers = Customer.objects(visible=True).count()
            active_customers = Customer.objects(visible=True, status='active').count()
            inactive_customers = Customer.objects(visible=True, status='inactive').count()
            
            return {
                'total_customers': total_customers,
                'active_customers': active_customers,
                'inactive_customers': inactive_customers
            }, 200
            
        except Exception as e:
            logger.error(f"Error getting customer stats: {str(e)}")
            return {'message': 'Erro ao obter estatísticas'}, 500