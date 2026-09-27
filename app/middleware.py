"""
Error handling and middleware for Agent Hub
"""
import time
from http import HTTPStatus
from typing import Dict, Any, Callable, Optional
from uuid import uuid4

from fastapi import FastAPI, Request, Response, HTTPException, status, Depends
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
import structlog

from .config import get_settings
from .logging import get_logger
from .models.errors import ProblemDetail, FieldError, problem_validation, problem_internal
from .api.routes_metrics import REQUESTS_TOTAL, REQUEST_DURATION_SECONDS

logger = get_logger(__name__)
settings = get_settings()


async def get_request_id(request: Request) -> str:
    """Extract or generate a request ID for tracing."""
    return getattr(request.state, "request_id", str(uuid4()))


class RequestTimingMiddleware(BaseHTTPMiddleware):
    """Middleware to track request timing and add request IDs"""
    
    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        # Generate request ID
        request_id = str(uuid4())
        request.state.request_id = request_id
        
        # Start timing
        start_time = time.time()
        
        # Add request ID to logs context
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(trace_id=request_id)
        
        # Log request start
        logger.info(
            "request_started",
            method=request.method,
            path=request.url.path,
            query=str(request.url.query) if request.url.query and not request.url.path.startswith("/v1/pi-hub") else None,
            user_agent=request.headers.get("user-agent"),
            client_ip=request.client.host if request.client else None
        )
        
        try:
            # Process request
            response = await call_next(request)
            
            # Calculate duration
            duration_ms = (time.time() - start_time) * 1000

            # Record Prometheus metrics
            REQUESTS_TOTAL.labels(
                method=request.method,
                endpoint=request.url.path,
                status=str(response.status_code)
            ).inc()
            REQUEST_DURATION_SECONDS.labels(
                endpoint=request.url.path
            ).observe(duration_ms / 1000)

            # Log response
            logger.info(
                "request_completed",
                status_code=response.status_code,
                duration_ms=round(duration_ms, 2)
            )
            
            # Add request ID to response headers
            response.headers["X-Request-ID"] = request_id
            response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"
            
            return response
            
        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000

            logger.error(
                "request_failed",
                error_type=type(e).__name__,
                duration_ms=round(duration_ms, 2)
            )

            # Record Prometheus metrics for error path
            REQUESTS_TOTAL.labels(method=request.method, endpoint=request.url.path, status="500").inc()
            REQUEST_DURATION_SECONDS.labels(endpoint=request.url.path).observe(duration_ms / 1000)

            # Return RFC 7807 Problem Details error response
            problem = problem_internal(
                detail="An unexpected error occurred",
                instance=request.url.path,
                trace_id=request_id
            )
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content=problem.model_dump(exclude_none=True),
                headers={
                    "X-Request-ID": request_id,
                    "X-Response-Time": f"{duration_ms:.2f}ms"
                }
            )


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Middleware to add security headers"""
    
    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        response = await call_next(request)
        
        # Add security headers
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        
        return response


async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Handle validation errors with RFC 7807 Problem Details format"""

    request_id = getattr(request.state, "request_id", str(uuid4()))
    instance = request.url.path

    # Convert validation errors to FieldError list
    field_errors = []
    for error in exc.errors():
        field_path = ".".join(str(loc) for loc in error["loc"])
        field_errors.append(FieldError(field=field_path, message=error["msg"]))

    logger.warning(
        "validation_error",
        errors=[{"field": e.field, "message": e.message} for e in field_errors],
        request_id=request_id
    )

    problem = problem_validation(
        detail="Request validation failed",
        instance=instance,
        trace_id=request_id,
        errors=field_errors
    )

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content=problem.model_dump(exclude_none=True),
        headers={"X-Request-ID": request_id}
    )


async def http_exception_handler_custom(request: Request, exc: HTTPException) -> JSONResponse:
    """Handle HTTP exceptions with RFC 7807 Problem Details format"""

    request_id = getattr(request.state, "request_id", str(uuid4()))
    instance = request.url.path

    # HTTPException.detail can be any object. Never stringify/log arbitrary
    # payloads: validation failures and exception reprs can contain credentials.
    log = logger.error if exc.status_code >= 500 else logger.warning
    log("http_exception", status_code=exc.status_code, request_id=request_id)

    try:
        title = HTTPStatus(exc.status_code).phrase
    except ValueError:
        title = f"HTTP {exc.status_code}"
    problem = ProblemDetail(
        title=title,
        status=exc.status_code,
        detail=exc.detail if isinstance(exc.detail, str) else title,
        instance=instance,
        trace_id=request_id,
    )
    if isinstance(exc.detail, dict):
        try:
            # Only the declared public ProblemDetail fields survive validation.
            # Transport status and request identity are authoritative, not payloads.
            problem = ProblemDetail.model_validate(
                {**exc.detail, "status": exc.status_code,
                 "instance": instance, "trace_id": request_id},
                strict=True,
            )
        except ValidationError:
            pass  # Malformed/non-problem JSON gets the safe status explanation.

    response = JSONResponse(
        status_code=exc.status_code,
        content=problem.model_dump(exclude_none=True),
        headers=exc.headers,
    )
    response.headers["X-Request-ID"] = request_id
    return response


async def general_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Handle general exceptions with RFC 7807 Problem Details format"""

    request_id = getattr(request.state, "request_id", str(uuid4()))
    instance = request.url.path

    logger.error(
        "unhandled_exception",
        error_type=type(exc).__name__,
        request_id=request_id
    )

    # Debug mode must not expose exception/credential values either.
    detail = "An unexpected error occurred"

    problem = problem_internal(
        detail=detail,
        instance=instance,
        trace_id=request_id
    )

    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=problem.model_dump(exclude_none=True),
        headers={"X-Request-ID": request_id}
    )


class APIKeyValidationError(HTTPException):
    """Custom exception for API key validation errors"""
    
    def __init__(self, detail: str = "Invalid or missing API key"):
        super().__init__(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


class TaskNotFoundError(HTTPException):
    """Custom exception for task not found errors"""
    
    def __init__(self, task_id: str):
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Task '{task_id}' not found"
        )


class AgentNotFoundError(HTTPException):
    """Custom exception for agent not found errors"""
    
    def __init__(self, agent_id: str):
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent '{agent_id}' not found"
        )


class TaskConflictError(HTTPException):
    """Custom exception for task conflict errors"""
    
    def __init__(self, detail: str):
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail=detail
        )


class AgentBusyError(HTTPException):
    """Custom exception for agent busy errors"""
    
    def __init__(self, agent_id: str):
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent '{agent_id}' is busy with another task"
        )


class RateLimitError(HTTPException):
    """Custom exception for rate limit errors"""
    
    def __init__(self, detail: str = "Rate limit exceeded"):
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail
        )


def setup_error_handlers(app: FastAPI) -> None:
    """Setup all error handlers for the application"""
    
    # Custom exception handlers
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(HTTPException, http_exception_handler_custom)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler_custom)
    app.add_exception_handler(Exception, general_exception_handler)


def setup_middleware(app: FastAPI) -> None:
    """Setup all middleware for the application"""
    
    # Add middleware in reverse order (last added = first executed)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestTimingMiddleware)