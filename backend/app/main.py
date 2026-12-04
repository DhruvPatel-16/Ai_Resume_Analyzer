from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from backend.app.core.config import settings
from backend.app.db.session import engine, ensure_db_initialized
from backend.app.db import models  # noqa: F401
from sqlalchemy import text
from backend.app.api.routes import auth, resumes, jobs, improvements, dashboard

app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
)

# Vercel Serverless Path Normalization Middleware
@app.middleware("http")
async def vercel_path_normalization(request: Request, call_next):
    """
    Normalizes paths when running behind Vercel serverless function rewrites.
    Restores the real destination path if Vercel routes through /api/index.py.
    """
    original_path = request.query_params.get("__path__")
    current_path = request.scope.get("path", "")
    if original_path and current_path in ("/api/index.py", "/api/index", "/api/", "/api", "/index.py", "/"):
        clean_path = original_path.split("?")[0]
        if not clean_path.startswith("/"):
            clean_path = f"/{clean_path}"
        request.scope["path"] = clean_path

    response = await call_next(request)
    return response

# Handle preflight OPTIONS requests gracefully
@app.options("/{full_path:path}")
async def preflight_handler(full_path: str):
    return JSONResponse(status_code=200, content={"status": "ok"})

# CORS middleware configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Custom error format handler for HTTPExceptions
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": f"HTTP_{exc.status_code}",
                "message": exc.detail,
            }
        },
    )

# Global unhandled exception handler to provide actionable error diagnostics instead of opaque 500s
@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "INTERNAL_SERVER_ERROR", "message": "Internal server error."}},
    )

# Include API Routers with standard /api prefix
app.include_router(auth.router, prefix=settings.API_V1_STR)
app.include_router(resumes.router, prefix=settings.API_V1_STR)
app.include_router(jobs.router, prefix=settings.API_V1_STR)
app.include_router(improvements.router, prefix=settings.API_V1_STR)
app.include_router(dashboard.router, prefix=settings.API_V1_STR)

# Also mount without /api prefix so Vercel rewrites work whether /api is preserved or stripped
app.include_router(auth.router, prefix="", include_in_schema=False)
app.include_router(resumes.router, prefix="", include_in_schema=False)
app.include_router(jobs.router, prefix="", include_in_schema=False)
app.include_router(improvements.router, prefix="", include_in_schema=False)
app.include_router(dashboard.router, prefix="", include_in_schema=False)

# Also mount under /api/index.py in case Vercel rewrites pass function name in path
app.include_router(auth.router, prefix="/api/index.py", include_in_schema=False)
app.include_router(resumes.router, prefix="/api/index.py", include_in_schema=False)
app.include_router(jobs.router, prefix="/api/index.py", include_in_schema=False)
app.include_router(improvements.router, prefix="/api/index.py", include_in_schema=False)
app.include_router(dashboard.router, prefix="/api/index.py", include_in_schema=False)

@app.get("/")
@app.get("/health")
@app.get("/api/health")
def health_check():
    try:
        ensure_db_initialized()
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "database": "unavailable", "database_type": engine.dialect.name},
        )
    return {
        "status": "healthy",
        "service": settings.PROJECT_NAME,
        "database": "connected",
        "database_type": engine.dialect.name,
        "llm_configured": bool(settings.LLM_API_KEY),
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.app.main:app", host="0.0.0.0", port=8000, reload=True)
