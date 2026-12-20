from rest_framework import serializers
from apps.core.anon_read import puede_ver_pii, seudonimo
from .models import Programacion
from apps.containers.serializers import ContainerListSerializer
from apps.drivers.serializers import DriverListSerializer
from apps.cds.serializers import CDListSerializer


class ProgramacionSerializer(serializers.ModelSerializer):
    container_detail = ContainerListSerializer(source='container', read_only=True)
    driver_detail = DriverListSerializer(source='driver', read_only=True)
    cd_detail = CDListSerializer(source='cd', read_only=True)
    horas_hasta_programacion = serializers.FloatField(read_only=True)
    requiere_conductor_urgente = serializers.BooleanField(read_only=True)
    
    class Meta:
        model = Programacion
        fields = '__all__'
        read_only_fields = ['created_at', 'updated_at', 'alerta_48h_enviada']


class ProgramacionListSerializer(serializers.ModelSerializer):
    """Serializer simplificado para listas"""
    container_id = serializers.CharField(source='container.container_id', read_only=True)
    container_id_formatted = serializers.CharField(source='container.container_id_formatted', read_only=True)
    driver_nombre = serializers.CharField(source='driver.nombre', read_only=True, allow_null=True)
    driver_patente = serializers.CharField(source='driver.patente', read_only=True, allow_null=True)
    container_tipo = serializers.CharField(source='container.tipo', read_only=True, allow_null=True)
    cd_nombre = serializers.CharField(source='cd.nombre', read_only=True)
    cd_lat = serializers.DecimalField(source='cd.lat', max_digits=9, decimal_places=6, read_only=True)
    cd_lng = serializers.DecimalField(source='cd.lng', max_digits=9, decimal_places=6, read_only=True)
    horas_hasta_programacion = serializers.FloatField(read_only=True)
    estado_container = serializers.CharField(source='container.estado', read_only=True)
    
    class Meta:
        model = Programacion
        fields = [
            'id', 'container_id', 'container_id_formatted', 'fecha_programada', 'cliente', 'cd_nombre', 'cd_lat', 'cd_lng',
            'driver_nombre', 'driver_patente', 'container_tipo', 'requiere_alerta', 'horas_hasta_programacion',
            'estado_container', 'fecha_asignacion', 'fecha_inicio_ruta',
            'fecha_arribo_cd', 'gps_arribo_lat', 'gps_arribo_lng', 'origen_arribo',
            'eta_minutos', 'eta_recalculado_min', 'distancia_km', 'patente_confirmada',
            'ruta_geojson', 'ruta_firma', 'prediccion_ml',
            'urgencia_servicio', 'requiere_seguimiento_especial',
            'clasificacion_sistema', 'nivel_confianza', 'decision_operador'
        ]

    # Lectura anonima: nombre y patente del conductor salen seudonimizados.
    def to_representation(self, instancia):
        datos = super().to_representation(instancia)
        peticion = self.context.get("request")
        if peticion is not None and puede_ver_pii(peticion):
            return datos
        for campo in ("driver_nombre", "driver_patente"):
            if campo in datos:
                datos[campo] = seudonimo(campo, datos.get(campo))
        return datos

class ProgramacionCreateSerializer(serializers.ModelSerializer):
    """Serializer para crear programaciones"""
    
    class Meta:
        model = Programacion
        fields = [
            'container', 'cd', 'fecha_programada', 'cliente', 'direccion_entrega', 'observaciones',
            'urgencia_servicio', 'requiere_seguimiento_especial',
            'ventana_horaria_inicio', 'ventana_horaria_fin'
        ]


class RutaManualSerializer(serializers.Serializer):
    """
    Serializer para crear rutas manuales (retiros desde puerto)
    """
    container_id = serializers.CharField(help_text='ID del contenedor a retirar')
    tipo_movimiento = serializers.ChoiceField(
        choices=['retiro_patio', 'retiro_directo'],
        help_text='Tipo de movimiento: retiro_patio (al Patio) o retiro_directo (directo a cliente)'
    )
    cd_destino_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text='ID del CD destino (solo para retiro_directo)'
    )
    fecha_programacion = serializers.DateTimeField(help_text='Fecha y hora de la programación')
    cliente = serializers.CharField(required=False, allow_blank=True)
    observaciones = serializers.CharField(required=False, allow_blank=True)
    
    def validate(self, data):
        """Validaciones personalizadas"""
        # Si es retiro_directo, debe tener cd_destino
        if data['tipo_movimiento'] == 'retiro_directo' and not data.get('cd_destino_id'):
            raise serializers.ValidationError({
                'cd_destino_id': 'cd_destino_id es requerido para retiro_directo'
            })
        
        # Verificar que el contenedor existe
        from apps.containers.models import Container
        try:
            container = Container.objects.get(container_id=data['container_id'])
            data['_container'] = container
        except Container.DoesNotExist:
            raise serializers.ValidationError({
                'container_id': f"Contenedor {data['container_id']} no encontrado"
            })
        
        # Verificar que el contenedor está liberado
        if container.estado not in ['liberado', 'por_arribar']:
            raise serializers.ValidationError({
                'container_id': f"Contenedor debe estar en estado 'liberado' o 'por_arribar'. Estado actual: {container.estado}"
            })
        
        # Verificar CD destino si es retiro_directo
        if data['tipo_movimiento'] == 'retiro_directo':
            from apps.cds.models import CD
            try:
                cd = CD.objects.get(id=data['cd_destino_id'])
                data['_cd_destino'] = cd
            except CD.DoesNotExist:
                raise serializers.ValidationError({
                    'cd_destino_id': f"CD {data['cd_destino_id']} no encontrado"
                })
        
        return data
