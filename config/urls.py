"""
URL Configuration for SoptraLoc TMS
"""
from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings
from django.conf.urls.static import static
from django.views.static import serve
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView, TokenVerifyView
import os

# Import viewsets
from apps.drivers.views import DriverViewSet, driver_login, driver_logout, driver_dashboard, monitoring
from apps.drivers.radar_views import radar_estado
from apps.containers.views import ContainerViewSet
from apps.programaciones.views import ProgramacionViewSet
from apps.notifications.views import NotificationViewSet
from apps.cds.views import CDViewSet

# Import frontend views
from apps.core.views import (
    inicio, home, asignacion, estados, importar,
    containers_list, container_detail,
    operaciones, operaciones_panel, drivers_list, cds_list, executive_dashboard,
    operaciones_diarias as operaciones_diarias_view,
    auditoria, cliente_portal, gestion, gestion_vacios,
    vista_operador,
    health,
)

# Import API views
from apps.events.api import auditoria_events
from apps.core.api_views import (
    dashboard_stats, dashboard_alertas, dashboard_operativo, analytics_conductores,
    analytics_eficiencia, analytics_tendencias, ml_learning_stats,
    operaciones_diarias
)

# Setup API router
router = DefaultRouter()
router.register(r'drivers', DriverViewSet, basename='driver')
router.register(r'containers', ContainerViewSet, basename='container')
router.register(r'programaciones', ProgramacionViewSet, basename='programacion')
router.register(r'cds', CDViewSet, basename='cd')
router.register(r'notifications', NotificationViewSet, basename='notification')

urlpatterns = [
    # Frontend pages
    path('', inicio, name='inicio'),
    path('health/', health, name='health'),
    path('dashboard/', home, name='home'),
    path('asignacion/', asignacion, name='asignacion'),
    path('estados/', estados, name='estados'),
    path('importar/', importar, name='importar'),
    path('containers/', containers_list, name='containers_list'),
    path('container/<str:container_id>/', container_detail, name='container_detail'),
    path('operaciones/', operaciones, name='operaciones'),
    path('operaciones/panel/', operaciones_panel, name='operaciones_panel'),
    path('cliente/', cliente_portal, name='cliente_portal'),
    path('gestion/', gestion, name='gestion'),
    path('gestion/vacios/', gestion_vacios, name='gestion_vacios'),
    path('vista/', vista_operador, name='vista_operador'),
    path('drivers/', drivers_list, name='drivers_list'),
    path('cds/', cds_list, name='cds_list'),
    path('executive/', executive_dashboard, name='executive_dashboard'),
    path('operaciones-diarias/', operaciones_diarias_view, name='operaciones_diarias_view'),
    path('monitoring/', monitoring, name='monitoring'),
    # Admin
    path('admin/', admin.site.urls),
    
    # Driver authentication
    path('driver/login/', driver_login, name='driver_login'),
    path('driver/logout/', driver_logout, name='driver_logout'),
    path('driver/dashboard/', driver_dashboard, name='driver_dashboard'),
    
    # API
    path('api/', include(router.urls)),
    # JWT (Fase 2): endpoints de token — ADICIONALES, no reemplazan nada.
    path('api/token/', TokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('api/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('api/token/verify/', TokenVerifyView.as_view(), name='token_verify'),
    
    # API Analytics and Stats
    path('api/radar/estado/', radar_estado, name='radar_estado'),
    path('api/dashboard/stats/', dashboard_stats, name='dashboard_stats'),
    path('api/dashboard/alertas/', dashboard_alertas, name='dashboard_alertas'),
    path('api/dashboard/operativo/', dashboard_operativo, name='dashboard_operativo'),
    path('api/analytics/conductores/', analytics_conductores, name='analytics_conductores'),
    path('api/analytics/eficiencia/', analytics_eficiencia, name='analytics_eficiencia'),
    path('api/analytics/tendencias/', analytics_tendencias, name='analytics_tendencias'),
    path('api/ml/learning-stats/', ml_learning_stats, name='ml_learning_stats'),
    path('api/operaciones/diarias/', operaciones_diarias, name='operaciones_diarias'),
    
    # API Authentication
    path('auditoria/', auditoria, name='auditoria'),
    path('api/auditoria/', auditoria_events, name='auditoria_events'),
    path('api-auth/', include('rest_framework.urls')),
    
    # Digital Asset Links for Android TWA
    re_path(r'^\.well-known/(?P<path>.*)$', serve, {
        'document_root': os.path.join(settings.BASE_DIR, 'static', '.well-known'),
    }),
]

# Static and media files
if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    if hasattr(settings, 'MEDIA_URL'):
        urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
