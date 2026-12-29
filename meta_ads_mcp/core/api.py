"""Core API functionality for Meta Ads API."""

from typing import Any, Dict, Optional, Callable
import json
import httpx
import asyncio
import functools
import os
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from . import auth
from .auth import needs_authentication, auth_manager, start_callback_server, shutdown_callback_server
from .graph_version import META_GRAPH_API_VERSION
from .utils import logger
from .resilience import with_resilience, safe_response

# Constants
META_GRAPH_API_BASE = f"https://graph.facebook.com/{META_GRAPH_API_VERSION}"
USER_AGENT = "meta-ads-mcp/1.0"

# Log key environment and configuration at startup
logger.info("Core API module initialized")
logger.info(f"Graph API Version: {META_GRAPH_API_VERSION}")
logger.info(f"META_APP_ID env var present: {'Yes' if os.environ.get('META_APP_ID') else 'No'}")


def redact_access_token_from_url(url: str) -> str:
    """Remove access_token parameter from URL to prevent token leakage."""
    parsed = urlparse(url)
    params = parse_qs(parsed.query, keep_blank_values=True)
    # Remove access_token and similar sensitive params
    for sensitive_param in ['access_token', 'token', 'api_key', 'key']:
        params.pop(sensitive_param, None)
    new_query = urlencode(params, doseq=True)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment))


def redact_access_tokens_in_body(obj: Any) -> Any:
    """Strip access_token from every URL string in a Graph API response body.

    Graph writes the request's access_token into paging.next / paging.previous
    because this server sends the token as a query parameter, and the list tools
    json.dumps the body straight into their output. Only strings that carry
    "access_token=" are rewritten; cursors and all other values pass through.
    """
    if isinstance(obj, dict):
        return {k: redact_access_tokens_in_body(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_access_tokens_in_body(v) for v in obj]
    if isinstance(obj, str) and "access_token=" in obj:
        return redact_access_token_from_url(obj)
    return obj


def ensure_act_prefix(account_id: str) -> str:
    """Ensure account_id has 'act_' prefix for Meta Ads API compatibility."""
    if not account_id:
        return account_id
    return f"act_{account_id}" if not account_id.startswith("act_") else account_id


def paused_only_create_error(tool_name: str, status: Any, enable_with: str) -> Optional[str]:
    """Return an error message unless ``status`` is PAUSED (case-insensitive).

    Create tools never start delivery: a new campaign, ad set or ad is created
    PAUSED (staging) and enabled separately once it has been checked.
    """
    if isinstance(status, str) and status.strip().upper() == "PAUSED":
        return None
    return (
        f"{tool_name} creates objects PAUSED only (got status={status!r}). "
        f"Create it PAUSED (the default), then enable it separately with "
        f"{enable_with}(status='ACTIVE')."
    )


class GraphAPIError(Exception):
    """Exception raised for errors from the Graph API."""
    def __init__(self, error_data: Dict[str, Any]):
        self.error_data = error_data
        self.message = error_data.get('message', 'Unknown Graph API error')
        super().__init__(self.message)
        
        # Log error details
        logger.error(f"Graph API Error: {self.message}")
        logger.debug(f"Error details: {error_data}")
        
        # Check if this is an auth error
        if "code" in error_data and error_data["code"] in [190, 102, 4]:
            # Common auth error codes
            logger.warning(f"Auth error detected (code: {error_data['code']}). Invalidating token.")
            auth_manager.invalidate_token()


async def make_api_request(
    endpoint: str,
    access_token: str,
    params: Optional[Dict[str, Any]] = None,
    method: str = "GET"
) -> Dict[str, Any]:
    """
    Make a request to the Meta Graph API.
    
    Args:
        endpoint: API endpoint path (without base URL)
        access_token: Meta API access token
        params: Additional query parameters
        method: HTTP method (GET, POST, DELETE)
    
    Returns:
        API response as a dictionary
    """
    # Validate access token before proceeding — throw, don't return error dict
    if not access_token:
        logger.error("API request attempted with blank access token")
        raise GraphAPIError({
            "message": "Authentication Required — no access token provided",
            "code": 190,
            "action_required": "Please authenticate first",
        })
        
    url = f"{META_GRAPH_API_BASE}/{endpoint}"
    
    headers = {
        "User-Agent": USER_AGENT,
    }
    
    # Shallow-copy the caller's params: this function injects the access_token
    # below. Mutating the caller's dict leaked the live token into any tool
    # response that echoes its params back after the call — update_ad_creative's
    # "attempted_updates" (Meta error subcode 1815573) and "update_data_sent"
    # both do. Wire format is unchanged; the token is still sent.
    # Ported from upstream 555ae48 (pipeboard-co/meta-ads-mcp#145).
    request_params = dict(params) if params else {}
    request_params["access_token"] = access_token
    
    # Logging the request (masking token for security)
    masked_params = {k: "***TOKEN***" if k == "access_token" else v for k, v in request_params.items()}
    logger.debug(f"API Request: {method} {url}")
    logger.debug(f"Request params: {masked_params}")
    
    # Check for app_id in params
    app_id = auth_manager.app_id
    logger.debug(f"Current app_id from auth_manager: {app_id}")
    
    from .resilience import MAX_RETRIES, BACKOFF_BASE, BACKOFF_MAX
    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            logger.debug("API request %s %s (attempt %d/%d)", method, endpoint, attempt, MAX_RETRIES)
            async with httpx.AsyncClient() as client:
                if method == "GET":
                    # For GET, JSON-encode dict/list params (e.g., targeting_spec) to proper strings
                    encoded_params = {}
                    for key, value in request_params.items():
                        if isinstance(value, (dict, list)):
                            encoded_params[key] = json.dumps(value)
                        else:
                            encoded_params[key] = value
                    response = await asyncio.wait_for(
                        client.get(url, params=encoded_params, headers=headers, timeout=30.0),
                        timeout=30.0,
                    )
                elif method == "POST":
                    # For Meta API, POST requests need data, not JSON
                    # Deep copy params so retries don't double-encode
                    post_params = dict(request_params)
                    if 'targeting' in post_params and isinstance(post_params['targeting'], dict):
                        post_params['targeting'] = json.dumps(post_params['targeting'])
                    for key, value in list(post_params.items()):
                        if isinstance(value, (list, dict)):
                            post_params[key] = json.dumps(value)

                    logger.debug(f"POST params (prepared): {masked_params}")
                    response = await asyncio.wait_for(
                        client.post(url, data=post_params, headers=headers, timeout=30.0),
                        timeout=30.0,
                    )
                elif method == "DELETE":
                    response = await asyncio.wait_for(
                        client.delete(url, params=request_params, headers=headers, timeout=30.0),
                        timeout=30.0,
                    )
                else:
                    raise ValueError(f"Unsupported HTTP method: {method}")

                response.raise_for_status()
                logger.debug(f"API Response status: {response.status_code}")

                # Ensure the response is JSON and return it as a dictionary
                try:
                    return redact_access_tokens_in_body(response.json())
                except json.JSONDecodeError:
                    return {
                        "text_response": response.text,
                        "status_code": response.status_code
                    }

        except asyncio.TimeoutError:
            last_error = TimeoutError(f"API request to {endpoint} timed out after 30s")
            logger.warning("API request %s timed out (attempt %d/%d)", endpoint, attempt, MAX_RETRIES)

        except httpx.HTTPStatusError as e:
            error_info = {}
            try:
                error_info = e.response.json()
            except Exception:
                error_info = {"status_code": e.response.status_code, "text": e.response.text}

            status_code = e.response.status_code
            logger.error(f"HTTP Error: {status_code} - {error_info}")

            # Transient errors: retry on 429 (rate limit) and 5xx (server errors)
            if status_code == 429 or status_code >= 500:
                last_error = e
                logger.warning(
                    "Transient HTTP %d on %s (attempt %d/%d)",
                    status_code, endpoint, attempt, MAX_RETRIES,
                )
                if attempt < MAX_RETRIES:
                    delay = min(BACKOFF_BASE * (2 ** (attempt - 1)), BACKOFF_MAX)
                    await asyncio.sleep(delay)
                continue

            # Non-transient errors: return immediately (no retry)
            # Check for authentication errors
            if status_code == 401 or status_code == 403:
                logger.warning("Detected authentication error (401/403)")
                auth_manager.invalidate_token()
            elif "error" in error_info:
                error_obj = error_info.get("error", {})
                if isinstance(error_obj, dict) and error_obj.get("code") in [190, 102, 4, 200, 10]:
                    logger.warning(f"Detected Facebook API auth error: {error_obj.get('code')}")
                    if error_obj.get("code") == 200 and "Provide valid app ID" in error_obj.get("message", ""):
                        logger.error("Meta API authentication configuration issue")
                        logger.error(f"Current app_id: {app_id}")
                        return {
                            "error": {
                                "message": "Meta API authentication configuration issue. Please check your app credentials.",
                                "original_error": error_obj.get("message"),
                                "code": error_obj.get("code")
                            }
                        }
                    auth_manager.invalidate_token()

            full_response = {
                "headers": dict(e.response.headers),
                "status_code": e.response.status_code,
                "url": redact_access_token_from_url(str(e.response.url)),
                "reason": getattr(e.response, "reason_phrase", "Unknown reason"),
                "request_method": e.request.method,
                "request_url": redact_access_token_from_url(str(e.request.url))
            }

            return {
                "error": {
                    "message": f"HTTP Error: {e.response.status_code}",
                    "details": error_info,
                    "full_response": full_response
                }
            }

        except Exception as e:
            last_error = e
            err_str = str(e).lower()

            # Non-retryable errors fail immediately
            if any(code in err_str for code in ("400", "invalid", "not found", "permission")):
                if "429" not in err_str and "rate" not in err_str:
                    logger.error(f"Non-retryable request error: {e}")
                    return {"error": {"message": str(e)}}

            logger.warning(
                "Request error on %s (attempt %d/%d): %s",
                endpoint, attempt, MAX_RETRIES, e,
            )

        # Backoff before next retry
        if attempt < MAX_RETRIES:
            delay = min(BACKOFF_BASE * (2 ** (attempt - 1)), BACKOFF_MAX)
            await asyncio.sleep(delay)

    # All retries exhausted
    logger.error("API request to %s failed after %d retries: %s", endpoint, MAX_RETRIES, last_error)
    return {"error": {"message": f"Request failed after {MAX_RETRIES} retries: {last_error}"}}


# Generic wrapper for all Meta API tools
def meta_api_tool(func):
    """Decorator for Meta API tools that handles authentication and error handling."""
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            # Log function call
            logger.debug(f"Function call: {func.__name__}")
            logger.debug(f"Args: {args}")
            # Log kwargs without sensitive info
            safe_kwargs = {k: ('***TOKEN***' if k == 'access_token' else v) for k, v in kwargs.items()}
            logger.debug(f"Kwargs: {safe_kwargs}")
            
            # Log app ID information
            app_id = auth_manager.app_id
            logger.debug(f"Current app_id: {app_id}")
            logger.debug(f"META_APP_ID env var: {os.environ.get('META_APP_ID')}")
            
            # If access_token is not in kwargs or not kwargs['access_token'], try to get it from auth_manager
            if 'access_token' not in kwargs or not kwargs['access_token']:
                try:
                    access_token = await auth.get_current_access_token()
                    if access_token:
                        kwargs['access_token'] = access_token
                        logger.debug("Using access token from auth_manager")
                    else:
                        logger.warning("No access token available from auth_manager")
                        # Add more details about why token might be missing
                        if auth_manager.app_id == "YOUR_META_APP_ID" or not auth_manager.app_id:
                            logger.error("TOKEN VALIDATION FAILED: No valid app_id configured")
                            logger.error("Please set META_APP_ID environment variable or configure in your code")
                        else:
                            logger.error("Check logs above for detailed token validation failures")
                except Exception as e:
                    logger.error(f"Error getting access token: {str(e)}")
                    # Add stack trace for better debugging
                    import traceback
                    logger.error(f"Stack trace: {traceback.format_exc()}")
            
            # Final validation - if we still don't have a valid token, return authentication required
            if 'access_token' not in kwargs or not kwargs['access_token']:
                logger.warning("No access token available, authentication needed")
                
                # Add more specific troubleshooting information
                auth_url = auth_manager.get_auth_url()
                app_id = auth_manager.app_id

                logger.error("TOKEN VALIDATION SUMMARY:")
                logger.error(f"- Current app_id: '{app_id}'")
                logger.error(f"- Environment META_APP_ID: '{os.environ.get('META_APP_ID', 'Not set')}'")
                logger.error(f"- META_ACCESS_TOKEN configured: {'Yes' if os.environ.get('META_ACCESS_TOKEN') else 'No'}")

                if app_id == "YOUR_META_APP_ID" or not app_id:
                    logger.error("ISSUE DETECTED: No valid Meta App ID configured")
                    logger.error("ACTION REQUIRED: Set META_APP_ID environment variable with a valid App ID, or set META_ACCESS_TOKEN directly")

                return json.dumps({
                    "error": {
                        "message": "Authentication Required",
                        "details": {
                            "description": "You need to authenticate with the Meta API before using this tool",
                            "action_required": "Please authenticate first",
                            "auth_url": auth_url,
                            "configuration_status": {
                                "app_id_configured": bool(app_id) and app_id != "YOUR_META_APP_ID",
                                "access_token_env_set": bool(os.environ.get("META_ACCESS_TOKEN")),
                            },
                            "troubleshooting": "Check logs for TOKEN VALIDATION FAILED messages",
                            "markdown_link": f"[Click here to authenticate with Meta Ads API]({auth_url})"
                        }
                    }
                }, indent=2)
                
            # Call the original function
            result = await func(*args, **kwargs)

            # If the result is a string (JSON), try to parse it to check for errors
            if isinstance(result, str):
                try:
                    result_dict = json.loads(result)
                except (json.JSONDecodeError, ValueError):
                    # Not JSON: wrap it in a dictionary
                    return json.dumps({"data": result}, indent=2)
                # Inspect errors without raising. Most errors have no
                # top-level "details" (make_api_request nests it under
                # "error"), and a KeyError here used to rewrap the whole
                # error as a {"data": "<json string>"} payload.
                if isinstance(result_dict, dict) and "error" in result_dict:
                    logger.error(f"Error in API response: {result_dict['error']}")
                    # If this is an app ID error, log more details
                    details = result_dict.get("details")
                    error_obj = details.get("error") if isinstance(details, dict) else None
                    if (
                        isinstance(error_obj, dict)
                        and error_obj.get("code") == 200
                        and "Provide valid app ID" in str(error_obj.get("message", ""))
                    ):
                        logger.error("Meta API authentication configuration issue")
                        logger.error(f"Current app_id: {app_id}")
                        # Replace the confusing error with a more user-friendly one
                        return json.dumps({
                            "error": {
                                "message": "Meta API Configuration Issue",
                                "details": {
                                    "description": "Your Meta API app is not properly configured",
                                    "action_required": "Check your META_APP_ID environment variable",
                                    "current_app_id": app_id,
                                    "original_error": error_obj.get("message")
                                }
                            }
                        }, indent=2)

            # If result is already a dictionary, ensure it's properly serialized
            if isinstance(result, dict):
                result = json.dumps(result, indent=2)

            # Apply safe_response to limit response size
            if isinstance(result, str):
                result = safe_response(result, func.__name__)

            return result
        except Exception as e:
            logger.error(f"Error in {func.__name__}: {str(e)}")
            return json.dumps({"error": str(e)}, indent=2)
    
    return wrapper 