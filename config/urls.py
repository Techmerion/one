from django.urls import path
from core import views
from apps.accounts import views as auth
from .routes import BUSINESS_ROUTES

urlpatterns = [
    path("push-worker.js", views.push_worker, name="push_worker"),
    path("", views.home, name="home"),
    path("health/", views.health, name="health"),
    path("health/status/", views.health_status, name="health_status"),
    path("activate/<uuid:invitation_id>/", auth.activation_page, name="activation_page"),
    path("app/windows/", auth.windows_app, name="windows_app"),
    path("terms/", auth.terms_page, name="terms"),
    path("terms/accept/", auth.accept_terms, name="accept_terms"),
    path("privacy/", auth.privacy_page, name="privacy"),
    path("security/", views.security_page, name="security"),
    path("auth/activation/start/", auth.start, name="activation_start"),
    path("auth/activation/pin/", auth.activation_pin, name="activation_pin"),
    path("auth/device/", auth.device_state, name="device_state"),
    path("auth/login/", auth.login_pin, name="login_pin"),
    path("auth/logout/", auth.logout, name="logout"),
]
from core import office  # noqa: E402 (imported beside the routes that use it)

urlpatterns += [
    path("office/", office.office_overview, name="office_overview"),
    path("office/clients/", office.office_provision, name="office_provision"),
    path("office/send/", office.office_compose, name="office_compose"),
    path("office/settings/", office.office_settings, name="office_settings"),
    path("office/keys/", office.office_keys, name="office_keys"),
    path("office/keys/<uuid:key_id>/revoke/", office.office_key_revoke, name="office_key_revoke"),
    path("office/staff/", office.office_staff, name="office_staff"),
    path(
        "office/staff/<uuid:staff_id>/deactivate/",
        office.office_staff_deactivate,
        name="office_staff_deactivate",
    ),
    path(
        "office/staff/<uuid:staff_id>/reinstate/",
        office.office_staff_reinstate,
        name="office_staff_reinstate",
    ),
    path(
        "office/staff/<uuid:staff_id>/devices/<uuid:device_id>/lock/",
        office.office_staff_device_lock,
        name="office_staff_device_lock",
    ),
    path("office/assignments/", office.office_assign, name="office_assign"),
    path("internal/worker/businesses/", views.worker_businesses, name="worker_businesses"),
]
from core import office_api  # noqa: E402 (imported beside the routes that use it)

# The office's API for its automations and agent (core/office_api.py), by key; clients by their ΑΦΜ.
urlpatterns += [
    path("api/office/", office_api.whoami, name="office_api_key"),
    path("api/office/clients/", office_api.clients, name="office_api_clients"),
    path("api/office/clients/<str:afm>/", office_api.client, name="office_api_client"),
    path(
        "api/office/clients/<str:afm>/requests/", office_api.client_requests, name="office_api_requests_read"
    ),
    path(
        "api/office/clients/<str:afm>/messages/", office_api.client_messages, name="office_api_messages_read"
    ),
    path("api/office/clients/<str:afm>/files/", office_api.client_files, name="office_api_files"),
    path(
        "api/office/clients/<str:afm>/files/<uuid:document_id>/",
        office_api.client_file,
        name="office_api_file",
    ),
    path("api/office/clients/<str:afm>/activity/", office_api.client_activity, name="office_api_activity"),
    path("api/office/clients/<str:afm>/security/", office_api.client_security, name="office_api_security"),
    path("api/office/figures/", office_api.figures, name="office_api_figures"),
    path("api/office/figures/period/", office_api.figures_period, name="office_api_figures_period"),
    path("api/office/obligations/", office_api.obligations, name="office_api_obligations"),
    path("api/office/messages/", office_api.messages, name="office_api_messages"),
    path("api/office/requests/", office_api.document_requests, name="office_api_requests"),
    path("api/office/requests/close/", office_api.close_requests, name="office_api_requests_close"),
]
urlpatterns += [
    path("b/<uuid:business_id>/" + route, getattr(views, fn), name=name)
    for route, fn, name in BUSINESS_ROUTES
]
