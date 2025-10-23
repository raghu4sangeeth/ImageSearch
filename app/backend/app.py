import os
import logging
from pathlib import Path
import subprocess
import json

from azure.identity import AzureDeveloperCliCredential, ManagedIdentityCredential
from azure.storage.blob import BlobServiceClient, generate_blob_sas, BlobSasPermissions
from quart import (
    Blueprint,
    Quart,
    current_app,
    jsonify,
    request,
    send_from_directory,
)
import mimetypes
from azure.search.documents.aio import SearchClient
from azure.search.documents.models import VectorizableTextQuery
from dotenv import load_dotenv
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.DEBUG)

CONFIG_SEARCH_CLIENT = "search_client"
CONFIG_BLOB_SERVICE_CLIENT = "blob_service_client"

bp = Blueprint("routes", __name__, static_folder="static")
# Fix Windows registry issue with mimetypes
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")

@bp.route("/")
async def index():
    return await bp.send_static_file("index.html")

@bp.route("/favicon.ico")
async def favicon():
    return await bp.send_static_file("favicon.ico")

@bp.route("/assets/<path:path>")
async def assets(path):
    return await send_from_directory(Path(__file__).resolve().parent / "static" / "assets", path)

@bp.route("/search", methods=["POST"])
async def search():
    if not request.is_json:
        return jsonify({"error": "request must be json"}), 415
    request_json = await request.get_json()
    search_text = request_json.get("search", "*")
    size = request_json.get("size", 10)
    
    search_client: SearchClient = current_app.config[CONFIG_SEARCH_CLIENT]
    blob_service_client: BlobServiceClient = current_app.config[CONFIG_BLOB_SERVICE_CLIENT]
    storage_account_name = os.environ["AZURE_STORAGE_ACCOUNT"]
    
    results = await search_client.search(
        search_text=None,
        top=size,
        vector_queries=[
            VectorizableTextQuery(
                k=size,
                fields="embedding",
                text=search_text
            )
        ],
        select="metadata_storage_path"
    )
    response_results = []
    async for result in results:
        original_url = result["metadata_storage_path"]
        sas_url = generate_blob_sas_url(original_url, blob_service_client, storage_account_name)
        response_results.append({
            "score": result["@search.score"],
            "url": sas_url
        })
    return jsonify(response_results)

def generate_blob_sas_url(blob_url: str, blob_service_client: BlobServiceClient, storage_account_name: str) -> str:
    """
    Generate a SAS URL for a blob with 30 minutes expiration using user delegation SAS.
    
    Args:
        blob_url: The full URL of the blob
        blob_service_client: The blob service client
        storage_account_name: The storage account name
    
    Returns:
        URL with SAS token or original URL if generation fails
    """
    try:
        # Extract container and blob name from the full URL
        # URL format: https://storageaccount.blob.core.windows.net/container/blob
        url_parts = blob_url.replace(f"https://{storage_account_name}.blob.core.windows.net/", "").split("/", 1)
        if len(url_parts) != 2:
            logger.warning(f"Could not parse blob URL: {blob_url}")
            return blob_url
            
        container_name = url_parts[0]
        blob_name = url_parts[1]
        
        # Set expiration time to 30 minutes from now
        expiry_time = datetime.utcnow() + timedelta(minutes=30)
        
        try:
            # Try user delegation SAS first (works with managed identity)
            delegation_key_start_time = datetime.utcnow()
            delegation_key_expiry_time = expiry_time
            
            # Get user delegation key
            user_delegation_key = blob_service_client.get_user_delegation_key(
                key_start_time=delegation_key_start_time,
                key_expiry_time=delegation_key_expiry_time
            )
            
            # Generate user delegation SAS token
            sas_token = generate_blob_sas(
                account_name=storage_account_name,
                container_name=container_name,
                blob_name=blob_name,
                user_delegation_key=user_delegation_key,
                permission=BlobSasPermissions(read=True),
                expiry=expiry_time
            )
            
            sas_url = f"{blob_url}?{sas_token}"
            logger.debug(f"Generated user delegation SAS URL for {blob_name}")
            return sas_url
            
        except Exception as delegation_error:
            logger.warning(f"User delegation SAS failed for {blob_name}: {delegation_error}")
            
            # Fallback: return original URL
            # In a production scenario, you might want to implement account key SAS as fallback
            logger.info(f"Returning original URL for {blob_name}")
            return blob_url
        
    except Exception as e:
        logger.error(f"Failed to generate SAS token for {blob_url}: {e}")
        return blob_url

@bp.before_app_serving
def setup_clients():
    AZURE_SEARCH_SERVICE = os.environ["AZURE_SEARCH_SERVICE"]
    AZURE_SEARCH_INDEX = os.environ["AZURE_SEARCH_INDEX"]
    AZURE_STORAGE_ACCOUNT = os.environ["AZURE_STORAGE_ACCOUNT"]
    
    if os.getenv("RUNNING_IN_PRODUCTION"):
        credential = ManagedIdentityCredential(client_id=os.environ["AZURE_CLIENT_ID"])
    else:
        credential = AzureDeveloperCliCredential(tenant_id=os.environ["AZURE_TENANT_ID"])
    
    # Setup search client
    search_client = SearchClient(
        endpoint=f"https://{AZURE_SEARCH_SERVICE}.search.windows.net",
        index_name=AZURE_SEARCH_INDEX,
        credential=credential
    )
    current_app.config[CONFIG_SEARCH_CLIENT] = search_client
    
    # Setup blob service client
    blob_service_client = BlobServiceClient(
        account_url=f"https://{AZURE_STORAGE_ACCOUNT}.blob.core.windows.net",
        credential=credential
    )
    current_app.config[CONFIG_BLOB_SERVICE_CLIENT] = blob_service_client

def load_azd_env():
    """Get path to current azd env file and load file using python-dotenv"""
    result = subprocess.run("azd env list -o json", shell=True, capture_output=True, text=True)
    if result.returncode != 0:
        raise Exception("Error loading azd env")
    env_json = json.loads(result.stdout)
    env_file_path = None
    for entry in env_json:
        if entry["IsDefault"]:
            env_file_path = entry["DotEnvPath"]
    if not env_file_path:
        raise Exception("No default azd env file found")
    logger.info(f"Loading azd env from {env_file_path}")
    load_dotenv(env_file_path, override=True)

def create_app():
    app = Quart(__name__)
    app.register_blueprint(bp)

    # Level should be one of https://docs.python.org/3/library/logging.html#logging-levels
    default_level = "INFO"  # In development, log more verbosely
    if os.getenv("RUNNING_IN_PRODUCTION"):  # In production, don't log as heavily
        default_level = "WARNING"
    logging.basicConfig(level=os.getenv("APP_LOG_LEVEL", default_level))

    if not os.getenv("RUNNING_IN_PRODUCTION"):
        load_azd_env()
        
    return app