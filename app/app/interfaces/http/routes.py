from fastapi import APIRouter

from app.interfaces.endpoints.knowbot_routes import admin_router as knowbot_admin_router
from app.interfaces.endpoints.knowbot_routes import web_router as knowbot_web_router
from app.interfaces.http.admin.auth import router as admin_auth_router
from app.interfaces.http.admin.diagnostics import router as admin_diagnostics_router
from app.interfaces.http.admin.selection import router as staff_router
from app.interfaces.http.internal.delivery_metrics import (
    router as delivery_metrics_router,
)
from app.interfaces.http.internal.incubation_requests import (
    router as incubation_requests_router,
)
from app.interfaces.http.internal.owner_grants import router as grants_router
from app.interfaces.http.internal.program_references import (
    router as program_references_router,
)
from app.interfaces.http.internal.supply_status import router as supply_status_router
from app.interfaces.http.internal.visit_topics import router as visit_topics_router
from app.interfaces.http.web.auth import router as web_auth_router
from app.interfaces.http.web.cross_app import router as web_cross_app_router
from app.interfaces.http.web.interactions import router as web_interactions_router
from app.interfaces.http.web.platform_preferences import router as preferences_router
from app.interfaces.http.web.visits import router as visits_router
from app.interfaces.http.web.workshop_editor import router as workshop_editor_router

router = APIRouter()
router.include_router(admin_auth_router)
router.include_router(staff_router)
router.include_router(web_auth_router)
router.include_router(admin_diagnostics_router)
router.include_router(delivery_metrics_router)
router.include_router(incubation_requests_router)
router.include_router(program_references_router)
router.include_router(supply_status_router)
router.include_router(web_interactions_router)
router.include_router(web_cross_app_router)
router.include_router(knowbot_web_router)
router.include_router(workshop_editor_router)
router.include_router(knowbot_admin_router)
router.include_router(preferences_router)
router.include_router(visit_topics_router)
router.include_router(visits_router)
router.include_router(grants_router)
