"""Authentication related functionality for Meta Ads API."""

from typing import Any, Dict, Optional
import time
import platform
import pathlib
import os
import webbrowser
import asyncio
import json
import secrets
from urllib.parse import urlencode
from .graph_version import META_GRAPH_API_VERSION
from .utils import logger
import requests

# Import from the new callback server module
from .callback_server import (
    start_callback_server,
    shutdown_callback_server,
    token_container,
    callback_server_port
)

# Auth constants
# Scope includes pages_show_list and pages_read_engagement to fix issue #16
# where get_account_pages failed for regular users due to missing page permissions
AUTH_SCOPE = "business_management,public_profile,pages_show_list,pages_read_engagement"
AUTH_REDIRECT_URI = "http://localhost:8888/callback"
# Authorization code flow (NOT implicit "token"): the token is never exposed in
# the redirect URL / browser history. The code is exchanged server-side using
# the app secret. CSRF is mitigated by a per-request random `state` (see below).
AUTH_RESPONSE_TYPE = "code"

# Log important configuration information
logger.info("Authentication module initialized")
logger.info(f"Auth scope: {AUTH_SCOPE}")
logger.info(f"Default redirect URI: {AUTH_REDIRECT_URI}")

# Global flag for authentication state
needs_authentication = False

# Meta configuration singleton
class MetaConfig:
    _instance = None
    
    def __new__(cls):
        if cls._instance is None:
            logger.debug("Creating new MetaConfig instance")
            cls._instance = super(MetaConfig, cls).__new__(cls)
            cls._instance.app_id = os.environ.get("META_APP_ID")
            if cls._instance.app_id:
                logger.info(f"MetaConfig initialized with app_id from env: {cls._instance.app_id}")
            else:
                logger.warning("META_APP_ID not set in environment — OAuth flow will fail")
        return cls._instance
    
    def set_app_id(self, app_id):
        """Set the Meta App ID for API calls.

        Stores the value on this singleton instance only. We deliberately do NOT
        mutate os.environ["META_APP_ID"] here: using process-global env as an
        inter-module bus made the dependency implicit and leaked state across tests.
        Other modules read the app_id via meta_config.get_app_id(), not the env var.
        """
        logger.info(f"Setting Meta App ID: {app_id}")
        self.app_id = app_id
    
    def get_app_id(self):
        """Get the current Meta App ID"""
        # Check if we have one set
        if hasattr(self, 'app_id') and self.app_id:
            logger.debug(f"Using app_id from instance: {self.app_id}")
            return self.app_id
        
        # If not, try environment variable
        env_app_id = os.environ.get("META_APP_ID", "")
        if env_app_id:
            logger.debug(f"Using app_id from environment: {env_app_id}")
            # Update our instance for future use
            self.app_id = env_app_id
            return env_app_id
        
        logger.warning("No app_id found in instance or environment variables")
        return ""
    
    def is_configured(self):
        """Check if the Meta configuration is complete"""
        app_id = self.get_app_id()
        configured = bool(app_id)
        logger.debug(f"MetaConfig.is_configured() = {configured} (app_id: {app_id})")
        return configured

# Create singleton instance
meta_config = MetaConfig()

class TokenInfo:
    """Stores token information including expiration"""
    def __init__(self, access_token: str, expires_in: Optional[int] = None, user_id: Optional[str] = None):
        self.access_token = access_token
        self.expires_in = expires_in
        self.user_id = user_id
        self.created_at = int(time.time())
        logger.debug(f"TokenInfo created. Expires in: {expires_in if expires_in else 'Not specified'}")
    
    def is_expired(self) -> bool:
        """Check if the token is expired"""
        if not self.expires_in:
            return False  # If no expiration is set, assume it's not expired
        
        current_time = int(time.time())
        return current_time > (self.created_at + self.expires_in)
    
    def serialize(self) -> Dict[str, Any]:
        """Convert to a dictionary for storage"""
        return {
            "access_token": self.access_token,
            "expires_in": self.expires_in,
            "user_id": self.user_id,
            "created_at": self.created_at
        }
    
    @classmethod
    def deserialize(cls, data: Dict[str, Any]) -> 'TokenInfo':
        """Create from a stored dictionary"""
        token = cls(
            access_token=data.get("access_token", ""),
            expires_in=data.get("expires_in"),
            user_id=data.get("user_id")
        )
        token.created_at = data.get("created_at", int(time.time()))
        return token


# The token cache holds a long-lived Meta access token, so it must be readable
# only by its owner (GHSA-prmg-4fr3-mm6x, ported from upstream d5eacee).
TOKEN_CACHE_FILE_MODE = 0o600
TOKEN_CACHE_DIR_MODE = 0o700


def _restrict_permissions(path: pathlib.Path, mode: int) -> None:
    """Narrow `path` to `mode` if it differs, best effort.

    Also repairs caches written by earlier versions, so the owner does not have
    to re-authenticate to get a private file. POSIX only: on Windows chmod
    cannot express "owner only", and access is governed by ACLs instead.
    """
    if platform.system() == "Windows":
        return
    try:
        if (path.stat().st_mode & 0o777) != mode:
            os.chmod(path, mode)
    except OSError as e:
        logger.warning(f"Could not restrict permissions on {path}: {e}")


class AuthManager:
    """Manages authentication with Meta APIs"""
    def __init__(self, app_id: str, redirect_uri: str = AUTH_REDIRECT_URI):
        self.app_id = app_id
        self.redirect_uri = redirect_uri
        self.token_info = None
        self._load_cached_token()
    
    def _get_token_cache_path(self) -> pathlib.Path:
        """Get the platform-specific path for token cache file"""
        if platform.system() == "Windows":
            base_path = pathlib.Path(os.environ.get("APPDATA", ""))
        elif platform.system() == "Darwin":  # macOS
            base_path = pathlib.Path.home() / "Library" / "Application Support"
        else:  # Assume Linux/Unix
            base_path = pathlib.Path.home() / ".config"
        
        # Create directory if it doesn't exist
        cache_dir = base_path / "meta-ads-mcp"
        cache_dir.mkdir(parents=True, exist_ok=True, mode=TOKEN_CACHE_DIR_MODE)
        # mkdir's mode is masked by the umask and is a no-op for a directory that
        # already exists, so narrow it explicitly either way.
        _restrict_permissions(cache_dir, TOKEN_CACHE_DIR_MODE)

        return cache_dir / "token_cache.json"
    
    def _load_cached_token(self) -> bool:
        """Load token from cache if available"""
        cache_path = self._get_token_cache_path()
        
        if not cache_path.exists():
            return False

        _restrict_permissions(cache_path, TOKEN_CACHE_FILE_MODE)

        try:
            with open(cache_path, "r") as f:
                data = json.load(f)
                
                # Validate the cached data structure
                required_fields = ["access_token", "created_at"]
                if not all(field in data for field in required_fields):
                    logger.warning("Cached token data is missing required fields")
                    return False
                
                # Check if the token looks valid (basic format check)
                if not data.get("access_token") or len(data["access_token"]) < 20:
                    logger.warning("Cached token appears malformed")
                    return False
                
                self.token_info = TokenInfo.deserialize(data)
                
                # Check if token is expired
                if self.token_info.is_expired():
                    logger.info("Cached token is expired, removing cache file")
                    # Remove the expired cache file
                    try:
                        cache_path.unlink()
                        logger.info(f"Removed expired token cache: {cache_path}")
                    except Exception as e:
                        logger.warning(f"Could not remove expired cache file: {e}")
                    self.token_info = None
                    return False
                
                # Additional validation: check if token is too old (more than 60 days)
                current_time = int(time.time())
                if self.token_info.created_at and (current_time - self.token_info.created_at) > (60 * 24 * 3600):
                    logger.warning("Cached token is too old (more than 60 days), removing cache file")
                    try:
                        cache_path.unlink()
                        logger.info(f"Removed old token cache: {cache_path}")
                    except Exception as e:
                        logger.warning(f"Could not remove old cache file: {e}")
                    self.token_info = None
                    return False
                
                logger.info(f"Loaded cached token (expires in {(self.token_info.created_at + self.token_info.expires_in) - int(time.time())} seconds)")
                return True
        except Exception as e:
            logger.error(f"Error loading cached token: {e}")
            # If there's any error reading the cache, try to remove the corrupted file
            try:
                cache_path.unlink()
                logger.info(f"Removed corrupted token cache: {cache_path}")
            except Exception as cleanup_error:
                logger.warning(f"Could not remove corrupted cache file: {cleanup_error}")
            return False
    
    def _save_token_to_cache(self) -> None:
        """Save token to cache file"""
        if not self.token_info:
            return

        cache_path = self._get_token_cache_path()

        try:
            # Use os.open with 0o600 (owner read/write only) to prevent world-readable
            # secrets. O_CREAT's mode only applies when the file is created, so an
            # existing cache from an earlier version is narrowed afterwards.
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            with os.fdopen(os.open(cache_path, flags, TOKEN_CACHE_FILE_MODE), "w") as f:
                json.dump(self.token_info.serialize(), f)
            _restrict_permissions(cache_path, TOKEN_CACHE_FILE_MODE)
            logger.info(f"Token cached at: {cache_path}")
        except Exception as e:
            logger.error(f"Error saving token to cache: {e}")
    
    def get_auth_url(self) -> str:
        """Generate the Facebook OAuth authorization-code URL.

        Mints a fresh high-entropy CSRF ``state`` per call and records it on the
        callback server's ``token_container`` so the callback handler can reject
        any forged callback whose state does not match.
        """
        # 32 bytes of entropy -> ~43 url-safe characters.
        state = secrets.token_urlsafe(32)
        token_container["expected_state"] = state

        params = {
            "client_id": self.app_id,
            "redirect_uri": self.redirect_uri,
            "scope": AUTH_SCOPE,
            "response_type": AUTH_RESPONSE_TYPE,
            "state": state,
        }
        return f"https://www.facebook.com/{META_GRAPH_API_VERSION}/dialog/oauth?{urlencode(params)}"
    
    def authenticate(self, force_refresh: bool = False) -> Optional[str]:
        """
        Authenticate with Meta APIs
        
        Args:
            force_refresh: Force token refresh even if cached token exists
            
        Returns:
            Access token if successful, None otherwise
        """
        # Check if we already have a valid token
        if not force_refresh and self.token_info and not self.token_info.is_expired():
            return self.token_info.access_token
        
        # Start the callback server if not already running
        try:
            port = start_callback_server()
            
            # Update redirect URI with the actual port
            self.redirect_uri = f"http://localhost:{port}/callback"
            
            # Generate the auth URL
            auth_url = self.get_auth_url()
            
            # Open browser with auth URL
            logger.info(f"Opening browser with URL: {auth_url}")
            webbrowser.open(auth_url)
            
            # We don't wait for the token here anymore
            # The token will be processed by the callback server
            # Just return None to indicate we've started the flow
            return None
        except Exception as e:
            logger.error(f"Failed to start callback server: {e}")
            logger.info("Callback server disabled. OAuth authentication flow cannot be used.")
            return None
    
    def get_access_token(self) -> Optional[str]:
        """
        Get the current access token, refreshing if necessary
        
        Returns:
            Access token if available, None otherwise
        """
        if not self.token_info or self.token_info.is_expired():
            return None
        
        return self.token_info.access_token
        
    def invalidate_token(self) -> None:
        """Invalidate the current token, usually because it has expired or is invalid"""
        if self.token_info:
            logger.info("Invalidating token: [TOKEN PRESENT]")
            self.token_info = None
            
            # Signal that authentication is needed
            global needs_authentication
            needs_authentication = True
            
            # Remove the cached token file
            try:
                cache_path = self._get_token_cache_path()
                if cache_path.exists():
                    os.remove(cache_path)
                    logger.info(f"Removed cached token file: {cache_path}")
            except Exception as e:
                logger.error(f"Error removing cached token file: {e}")
    
    def clear_token(self) -> None:
        """Alias for invalidate_token for consistency with other APIs"""
        self.invalidate_token()


def process_token_response(token_container, auth_manager=None):
    """Process the token response from Facebook.

    Args:
        token_container: dict with the OAuth token (and optional expires_in).
        auth_manager: the AuthManager to store the token on. Passed explicitly so the
            dependency is visible and testable. Defaults to the module singleton for
            backward compatibility with the callback-server call site — but callers
            SHOULD pass it. This replaces the old `global auth_manager` +
            `except NameError` pattern, which relied on the name happening to be
            defined by import order.

    Returns:
        True if a token was stored, False if the container was empty.
    """
    global needs_authentication
    if auth_manager is None:
        auth_manager = globals()["auth_manager"]

    # Authorization-code flow (H6): the callback stores an `auth_code` that must
    # be exchanged server-side for an access token. Prefer this path when a code
    # is present; fall back to the legacy implicit-flow direct token otherwise.
    if token_container and token_container.get('auth_code'):
        logger.info("Processing authorization code from Meta OAuth callback")
        code = token_container['auth_code']
        redirect_uri = token_container.get('redirect_uri', AUTH_REDIRECT_URI)
        token_info = exchange_authorization_code_for_token(code, redirect_uri)

        if not token_info:
            logger.error("Authorization code exchange failed; no token stored")
            needs_authentication = True
            return False

        auth_manager.token_info = token_info
        logger.info(f"Token info set in auth_manager, expires in {token_info.expires_in} seconds")
        try:
            auth_manager._save_token_to_cache()
            logger.info(f"Token saved to cache at {auth_manager._get_token_cache_path()}")
        except Exception as e:
            logger.error(f"Error saving token to cache: {e}")

        needs_authentication = False
        return True

    if not (token_container and token_container.get('token')):
        logger.warning("Received empty token in process_token_response")
        needs_authentication = True
        return False

    logger.info("Processing token response from Facebook OAuth")

    short_lived_token = token_container['token']
    long_lived_token_info = exchange_token_for_long_lived(short_lived_token)

    if long_lived_token_info:
        logger.info(f"Successfully exchanged for long-lived token (expires in {long_lived_token_info.expires_in} seconds)")
        token_info = long_lived_token_info
    else:
        logger.warning("Failed to exchange for long-lived token, using short-lived token instead")
        token_info = TokenInfo(
            access_token=short_lived_token,
            expires_in=token_container.get('expires_in', 0),
        )

    auth_manager.token_info = token_info
    logger.info(f"Token info set in auth_manager, expires in {token_info.expires_in} seconds")

    try:
        auth_manager._save_token_to_cache()
        logger.info(f"Token saved to cache at {auth_manager._get_token_cache_path()}")
    except Exception as e:
        logger.error(f"Error saving token to cache: {e}")

    needs_authentication = False
    return True


def exchange_token_for_long_lived(short_lived_token):
    """
    Exchange a short-lived token for a long-lived token (60 days validity).
    
    Args:
        short_lived_token: The short-lived access token received from OAuth flow
        
    Returns:
        TokenInfo object with the long-lived token, or None if exchange failed
    """
    logger.info("Attempting to exchange short-lived token for long-lived token")
    
    try:
        # Get the app ID from the configuration
        app_id = meta_config.get_app_id()
        
        # Get the app secret - this should be securely stored
        app_secret = os.environ.get("META_APP_SECRET", "")
        
        if not app_id or not app_secret:
            logger.error("Missing app_id or app_secret for token exchange")
            return None
            
        # Make the API request to exchange the token
        url = f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/oauth/access_token"
        params = {
            "grant_type": "fb_exchange_token",
            "client_id": app_id,
            "client_secret": app_secret,
            "fb_exchange_token": short_lived_token
        }
        
        logger.debug(f"Making token exchange request to {url}")
        response = requests.get(url, params=params)
        
        if response.status_code == 200:
            data = response.json()
            logger.debug(f"Token exchange response: {data}")
            
            # Create TokenInfo from the response
            # The response includes access_token and expires_in (in seconds)
            new_token = data.get("access_token")
            expires_in = data.get("expires_in")
            
            if new_token:
                logger.info(f"Received long-lived token, expires in {expires_in} seconds (~{expires_in//86400} days)")
                return TokenInfo(
                    access_token=new_token,
                    expires_in=expires_in
                )
            else:
                logger.error("No access_token in exchange response")
                return None
        else:
            logger.error(f"Token exchange failed with status {response.status_code}: {response.text}")
            return None
    except Exception as e:
        logger.error(f"Error exchanging token: {e}")
        return None


def exchange_authorization_code_for_token(code, redirect_uri):
    """Exchange an OAuth authorization code for an access token.

    This is the server-side step of the authorization-code flow (response_type=
    code). The code returned to the redirect URI is exchanged — using the app
    secret — for an access token. The token is never exposed in the browser URL.

    Args:
        code: The authorization code from the OAuth callback.
        redirect_uri: The redirect URI used in the authorize request. Meta
            requires this to match the original request exactly.

    Returns:
        TokenInfo with the access token, or None if the exchange failed.
    """
    logger.info("Exchanging authorization code for access token")

    try:
        app_id = meta_config.get_app_id()
        app_secret = os.environ.get("META_APP_SECRET", "")

        if not app_id or not app_secret:
            logger.error("Missing app_id or app_secret for authorization code exchange")
            return None

        url = f"https://graph.instagram.com/{META_GRAPH_API_VERSION}/oauth/access_token"
        params = {
            "client_id": app_id,
            "client_secret": app_secret,
            "redirect_uri": redirect_uri,
            "code": code,
            "grant_type": "authorization_code",
        }

        logger.debug(f"Making authorization code exchange request to {url}")
        response = requests.post(url, data=params)

        if response.status_code == 200:
            data = response.json()
            access_token = data.get("access_token")
            expires_in = data.get("expires_in")

            if access_token:
                logger.info(
                    f"Received access token from code exchange, expires in {expires_in} seconds"
                )
                return TokenInfo(access_token=access_token, expires_in=expires_in)
            else:
                logger.error("No access_token in authorization code exchange response")
                return None
        else:
            logger.error(
                f"Authorization code exchange failed with status {response.status_code}: {response.text}"
            )
            return None
    except Exception as e:
        logger.error(f"Error exchanging authorization code: {e}")
        return None


async def get_current_access_token() -> Optional[str]:
    """Get the current access token from auth manager"""
    # Check for environment variable first - this takes highest precedence
    env_token = os.environ.get("META_ACCESS_TOKEN")
    if env_token:
        logger.debug("Using access token from META_ACCESS_TOKEN environment variable")
        # Basic validation
        if len(env_token) < 20:  # Most Meta tokens are much longer
            logger.error(f"TOKEN VALIDATION FAILED: Token from environment variable appears malformed (length: {len(env_token)})")
            return None
        return env_token
        
    # Use the singleton auth manager
    global auth_manager
    
    # Log the function call and current app ID
    logger.debug("get_current_access_token() called")
    app_id = meta_config.get_app_id()
    logger.debug(f"Current app_id: {app_id}")
    
    # Check if app_id is valid
    if not app_id:
        logger.error("TOKEN VALIDATION FAILED: No valid app_id configured")
        logger.error("Please set META_APP_ID environment variable or configure via meta_config.set_app_id()")
        return None
    
    # Attempt to get access token
    try:
        token = auth_manager.get_access_token()
        
        if token:
            # Add basic token validation - check if it looks like a valid token
            if len(token) < 20:  # Most Meta tokens are much longer
                logger.error(f"TOKEN VALIDATION FAILED: Token appears malformed (length: {len(token)})")
                auth_manager.invalidate_token()
                return None
                
            logger.debug("Access token found in auth_manager: [TOKEN PRESENT]")
            return token
        else:
            logger.warning("No valid access token available in auth_manager")
            
            # Check why token might be missing
            if hasattr(auth_manager, 'token_info') and auth_manager.token_info:
                if auth_manager.token_info.is_expired():
                    logger.error("TOKEN VALIDATION FAILED: Token is expired")
                    # Add expiration details
                    if hasattr(auth_manager.token_info, 'expires_in') and auth_manager.token_info.expires_in:
                        expiry_time = auth_manager.token_info.created_at + auth_manager.token_info.expires_in
                        current_time = int(time.time())
                        expired_seconds_ago = current_time - expiry_time
                        logger.error(f"Token expired {expired_seconds_ago} seconds ago")
                elif not auth_manager.token_info.access_token:
                    logger.error("TOKEN VALIDATION FAILED: Token object exists but access_token is empty")
                else:
                    logger.error("TOKEN VALIDATION FAILED: Token exists but was rejected for unknown reason")
            else:
                logger.error("TOKEN VALIDATION FAILED: No token information available")
                
            # Suggest next steps for troubleshooting
            logger.error("To fix: Try re-authenticating or check if your token has been revoked")
            return None
    except Exception as e:
        logger.error(f"Error getting access token: {str(e)}")
        import traceback
        logger.error(f"Token validation stacktrace: {traceback.format_exc()}")
        return None


def login():
    """
    Start the login flow to authenticate with Meta
    """
    logger.info("Starting Meta Ads authentication flow...")

    try:
        # Start the callback server first
        try:
            port = start_callback_server()
        except Exception as callback_error:
            logger.error(f"Callback server error: {callback_error}")
            logger.info("Callback server is disabled. Please use an alternative authentication method:")
            logger.info("- Set META_ACCESS_TOKEN environment variable with a Meta System User token")
            return

        # Get the auth URL and open the browser
        auth_url = auth_manager.get_auth_url()
        logger.info(f"Opening browser with URL: {auth_url}")
        webbrowser.open(auth_url)

        # Wait for token to be received
        logger.info("Waiting for authentication to complete...")
        max_wait = 300  # 5 minutes
        wait_interval = 2  # 2 seconds

        for _ in range(max_wait // wait_interval):
            if token_container["token"]:
                token = token_container["token"]
                logger.info("Authentication successful!")
                # Verify token works by getting basic user info
                try:
                    from .api import make_api_request
                    result = asyncio.run(make_api_request("me", token, {}))
                    logger.info(f"Authenticated as: {result.get('name', 'Unknown')} (ID: {result.get('id', 'Unknown')})")
                    return
                except Exception as e:
                    logger.warning(f"Could not verify token: {e}")
                    return
            time.sleep(wait_interval)

        logger.warning("Authentication timed out. Please try again.")
    except Exception as e:
        logger.error(f"Error during authentication: {e}")
        logger.info(f"Direct authentication URL: {auth_manager.get_auth_url()}")
        logger.info("You can manually open this URL in your browser to complete authentication.")

# Initialize auth manager — will use env var or configured value at runtime
META_APP_ID = os.environ.get("META_APP_ID") or ""

# Create the auth manager
auth_manager = AuthManager(META_APP_ID) 