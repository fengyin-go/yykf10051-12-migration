"""业务路由汇总：迁移凭据路由需先于通用资源路由注册，
否则 /api/migration/... 会被 /api/{module}/{entry_id} 抢先匹配。"""
from app.routers import migration, resource

ROUTERS = [migration.router, resource.router]
