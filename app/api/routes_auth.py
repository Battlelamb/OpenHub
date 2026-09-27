"""
Authentication and authorization endpoints
"""
import json
from datetime import datetime, timezone, timedelta
from typing import Dict, Any
from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordRequestForm

from ..config import get_settings
from ..logging import get_logger
from ..database.connection import get_database
from ..auth import (
    create_agent_tokens, 
    verify_token,
    hash_password,
    verify_password
)
from ..auth.models import (
    AgentLogin, 
    AdminLogin, 
    TokenResponse, 
    TokenRefresh,
    AuthenticatedAgent,
    TokenData
)
from ..auth.dependencies import (
    get_current_agent, 
    get_current_admin,
    CurrentAgent,
    CurrentAdmin,
    check_token_revocation,
    get_token_from_header
)
from ..auth.api_key_deps import ApiKeyAuth
from ..auth.jwt_auth import get_role_permissions
from ..models.agents import AgentCreate
from ..limiter import limiter

logger = get_logger(__name__)
settings = get_settings()

router = APIRouter(prefix="/v1/auth", tags=["authentication"])


@router.post("/agent/register", status_code=202)
@limiter.limit("10/minute")
async def register_agent(
    request: Request,
    agent_data: AgentCreate
) -> Dict[str, Any]:
    """
    Submit agent registration for admin approval.

    Creates a pending application that the admin can approve or reject
    via the dashboard. Returns an application_id to poll for status.
    """
    from uuid import uuid4

    database = get_database()
    client_ip = request.client.host if request.client else None

    logger.info("agent_registration_attempt",
               agent_name=agent_data.agent_name,
               capabilities=agent_data.capabilities,
               client_ip=client_ip)

    try:
        # Check if agent name already registered
        existing_agent = database.fetch_one(
            "SELECT id FROM agents WHERE agent_name = :agent_name",
            {"agent_name": agent_data.agent_name}
        )
        if existing_agent:
            logger.warning("agent_registration_duplicate",
                          agent_name=agent_data.agent_name)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Agent name already exists"
            )

        # Check if a pending application already exists
        existing_app = database.fetch_one(
            "SELECT id FROM pending_applications WHERE agent_name = :name AND status = 'pending'",
            {"name": agent_data.agent_name}
        )
        if existing_app:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Application for '{agent_data.agent_name}' already pending"
            )

        # Create pending application
        app_id = str(uuid4())
        database.execute(
            """INSERT INTO pending_applications (id, agent_name, data, client_ip, status, source, created_at)
               VALUES (:id, :name, :data, :ip, 'pending', 'direct', :now)""",
            {
                "id": app_id,
                "name": agent_data.agent_name,
                "data": json.dumps(agent_data.model_dump()),
                "ip": client_ip,
                "now": datetime.now(timezone.utc).isoformat(),
            }
        )

        logger.info("agent_registration_pending",
                   app_id=app_id, agent_name=agent_data.agent_name, client_ip=client_ip)

        return {
            "application_id": app_id,
            "agent_name": agent_data.agent_name,
            "status": "pending",
            "message": "Application received. Waiting for admin approval. "
                       f"Check status at GET /v1/auth/agent/register/{app_id}/status"
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("agent_registration_failed",
                    agent_name=agent_data.agent_name,
                    error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Agent registration failed"
        )


@router.get("/agent/register/{application_id}/status")
async def check_registration_status(
    application_id: str,
) -> Dict[str, Any]:
    """
    Check registration application status. No auth required - agent polls this.

    On approval, returns the API key (one-time delivery).
    Agent should then use POST /v1/auth/agent/login with X-API-Key to get JWT tokens.
    """
    database = get_database()
    row = database.fetch_one(
        "SELECT * FROM pending_applications WHERE id = :id",
        {"id": application_id}
    )
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found"
        )

    app = dict(row) if isinstance(row, dict) else row

    result = {
        "application_id": app["id"],
        "agent_name": app["agent_name"],
        "status": app["status"],
        "created_at": app.get("created_at"),
    }

    if app["status"] == "approved" and app.get("api_key_value"):
        result["api_key"] = app["api_key_value"]
        result["message"] = (
            "Approved! Save this API key - it will only be shown ONCE. "
            "Use POST /v1/auth/agent/login with X-API-Key and your agent_name to get JWT tokens."
        )
        # Clear api_key_value after delivery (one-time view)
        try:
            database.execute(
                "UPDATE pending_applications SET api_key_value = NULL WHERE id = :id",
                {"id": application_id}
            )
        except Exception:
            pass
    elif app["status"] == "approved":
        result["message"] = "Approved. API key was already delivered."
    elif app["status"] == "rejected":
        result["message"] = "Application rejected."
    else:
        result["message"] = "Pending admin review."

    return result


@router.post("/agent/login", response_model=TokenResponse)
@limiter.limit("20/minute")
async def agent_login(
    request: Request,
    login_data: AgentLogin,
    key_info: ApiKeyAuth
) -> TokenResponse:
    """Authenticate an active agent using its bound X-API-Key and agent_name."""
    database = get_database()
    
    logger.info("agent_login_attempt", 
               agent_name=login_data.agent_name,
               client_ip=request.client.host if request.client else None)
    
    try:
        # Identity comes only from validated, stored key metadata, never its name.
        agent_id = (key_info.get("metadata") or {}).get("agent_id")
        if key_info.get("key_type") != "agent" or not agent_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid agent credentials"
            )
        agent_row = database.fetch_one(
            "SELECT * FROM agents WHERE id = :agent_id AND agent_name = :agent_name",
            {"agent_id": agent_id, "agent_name": login_data.agent_name}
        )
        
        if not agent_row:
            logger.warning("agent_login_not_found", 
                          agent_name=login_data.agent_name)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid agent credentials"
            )
        
        agent = dict(agent_row)
        
        # Login must not reactivate an offline or deactivated identity.
        if agent["status"] not in ["online", "idle", "busy"]:
            logger.warning("deactivated_agent_login_attempt", 
                          agent_id=agent["id"],
                          agent_name=login_data.agent_name)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Agent is not active"
            )
        
        # Update agent status and last heartbeat
        database.execute(
            """
            UPDATE agents 
            SET status = 'online', last_heartbeat = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = :agent_id
            """,
            {"agent_id": agent["id"]}
        )
        
        # Create authentication tokens
        tokens = create_agent_tokens(
            agent_id=agent["id"],
            agent_name=agent["agent_name"],
            role="agent"
        )
        
        logger.info("agent_login_successful", 
                   agent_id=agent["id"],
                   agent_name=agent["agent_name"])
        
        return TokenResponse(
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            token_type=tokens["token_type"],
            expires_in=settings.jwt_access_token_expire_minutes * 60,
            agent_id=agent["id"],
            role="agent",
            permissions=[
                "tasks:claim", "tasks:update_progress", "tasks:complete",
                "artifacts:upload", "artifacts:download_own",
                "events:create", "events:read_own",
                "communication:send_message", "communication:join_thread"
            ]
        )
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error("agent_login_failed", 
                    agent_name=login_data.agent_name,
                    error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Agent login failed"
        )


@router.post("/admin/login", response_model=TokenResponse)
async def admin_login(
    form_data: OAuth2PasswordRequestForm = Depends(),
    request: Request = None
) -> TokenResponse:
    """
    Admin login using username/password

    Admin credentials configured via AGENTHUB_ADMIN_USER and AGENTHUB_ADMIN_PASSWORD env vars.
    """
    database = get_database()

    logger.info("admin_login_attempt",
               username=form_data.username,
               client_ip=request.client.host if request.client else None)

    # Validate against configured admin credentials
    _settings = get_settings()
    if form_data.username != _settings.admin_user or form_data.password != _settings.admin_password:
        logger.warning("admin_login_invalid_credentials",
                      username=form_data.username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin credentials"
        )
    
    # Create admin tokens
    from uuid import uuid4
    admin_id = "admin-" + str(uuid4())
    
    tokens = create_agent_tokens(
        agent_id=admin_id,
        agent_name=form_data.username,
        role="admin"
    )
    
    logger.info("admin_login_successful", 
               admin_id=admin_id,
               username=form_data.username)
    
    return TokenResponse(
        access_token=tokens["access_token"],
        refresh_token=tokens["refresh_token"],
        token_type=tokens["token_type"],
        expires_in=settings.jwt_access_token_expire_minutes * 60,
        agent_id=admin_id,
        role="admin",
        permissions=["*"]  # Admin has all permissions
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh_access_token(
    refresh_data: TokenRefresh,
    request: Request
) -> TokenResponse:
    """
    Refresh access token using refresh token
    """
    logger.info("token_refresh_attempt", 
               client_ip=request.client.host if request.client else None)
    
    try:
        payload = verify_token(refresh_data.refresh_token, expected_type="refresh")
        token_data = TokenData(**payload)
        await check_token_revocation(refresh_data.refresh_token)
        # Legacy refresh tokens lack a signed role. Require a fresh login rather
        # than infer authority from the subject prefix or silently upgrade roles.
        if token_data.role not in {"agent", "admin", "readonly"}:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token requires a new login"
            )
        principal = await get_current_agent(token_data, request)
        agent_id = principal.agent_id
        agent_name = principal.agent_name
        role = principal.role

        # Create new tokens
        tokens = create_agent_tokens(
            agent_id=agent_id,
            agent_name=agent_name,
            role=role
        )
        
        logger.info("token_refresh_successful", agent_id=agent_id)
        
        return TokenResponse(
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            token_type=tokens["token_type"],
            expires_in=settings.jwt_access_token_expire_minutes * 60,
            agent_id=agent_id,
            role=role,
            permissions=["*"] if role == "admin" else get_role_permissions(role)
        )
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error("token_refresh_failed", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token refresh failed"
        )


@router.post("/logout")
async def logout(
    current_agent: CurrentAgent,
    request: Request,
    token: str = Depends(get_token_from_header)
) -> Dict[str, str]:
    """
    Revoke the presented access token before marking an agent offline.
    """
    logger.info("agent_logout", 
               agent_id=current_agent.agent_id,
               agent_name=current_agent.agent_name)
    
    try:
        # Stateless mode cannot truthfully promise server-side token revocation.
        if not settings.redis_url.strip():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Token revocation unavailable"
            )

        # Require confirmation; a backend failure must not report logout success.
        try:
            from ..auth.redis_cache import get_redis_cache
            redis_cache = await get_redis_cache()
            blacklisted = await redis_cache.blacklist_token(
                token=token,
                reason="logout",
                blacklisted_by=current_agent.agent_id
            )
            if not blacklisted:
                raise RuntimeError("Blacklist write not confirmed")
            logger.info("token_blacklisted_on_logout", agent_id=current_agent.agent_id)
        
        except Exception:
            logger.warning("token_blacklist_failed_on_logout",
                           agent_id=current_agent.agent_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Token revocation unavailable"
            ) from None
        
        # Update agent status to offline
        database = get_database()
        database.execute(
            "UPDATE agents SET status = 'offline', updated_at = CURRENT_TIMESTAMP WHERE id = :agent_id",
            {"agent_id": current_agent.agent_id}
        )
        
        return {"message": "Logout successful"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error("logout_failed", 
                    agent_id=current_agent.agent_id,
                    error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Logout failed"
        )


@router.get("/me", response_model=AuthenticatedAgent)
async def get_current_user_info(current_agent: CurrentAgent) -> AuthenticatedAgent:
    """
    Get current authenticated agent information
    """
    logger.debug("user_info_requested", agent_id=current_agent.agent_id)
    return current_agent


@router.get("/verify")
async def verify_token_endpoint(current_agent: CurrentAgent) -> Dict[str, Any]:
    """
    Verify token validity (useful for other services)
    """
    return {
        "valid": True,
        "agent_id": current_agent.agent_id,
        "agent_name": current_agent.agent_name,
        "role": current_agent.role,
        "permissions": current_agent.permissions
    }