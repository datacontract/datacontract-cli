import importlib.resources as resources
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict

import requests

from datacontract.config import Config
from datacontract.engines.http_api import (
    ApiSession,
    bounded_request,
    confine_to_public_addresses,
    private_address_refusal,
)
from datacontract.integration.entropy_data import _get_api_key_or_none, is_platform_url
from datacontract.model.exceptions import DataContractException
from datacontract.model.run import ResultEnum

DEFAULT_DATA_CONTRACT_SCHEMA = "datacontract-1.2.1.schema.json"
MAX_SCHEMA_RESPONSE_BYTES = 2 * 1024 * 1024

logger = logging.getLogger(__name__)


def fetch_schema(
    location: str | Path = None,
    config: Config | None = None,
    send_api_key: bool = True,
    public_addresses_only: bool = False,
) -> Dict[str, Any]:
    """
    Fetch and return a JSON schema from a given location.

    This function retrieves a JSON schema either from a URL or a local file path.
    If no location is provided, it defaults to the DataContract schema URL.

    Args:
        location: The URL or file path of the schema.
        config: The configuration that holds the Entropy Data API key and host.
        send_api_key: Whether a URL on the Entropy Data host is fetched with the API key.
        public_addresses_only: Whether a URL on a private network address is refused.

    Returns:
        The JSON schema as a dictionary.

    Raises:
        DataContractException: If the local file is missing or the remote schema cannot be read within its budgets.
        json.JSONDecodeError: If there's an error decoding the JSON schema.

    """
    if location is None:
        logger.info("Use default bundled schema " + DEFAULT_DATA_CONTRACT_SCHEMA)
        schemas = resources.files("datacontract")
        schema_file = schemas.joinpath("schemas", DEFAULT_DATA_CONTRACT_SCHEMA)
        with schema_file.open("r", encoding="utf-8") as file:
            schema = json.load(file)
    else:
        # Convert Path objects to strings for string operations
        location_str = str(location)

        if location_str.startswith("http://") or location_str.startswith("https://"):
            logger.debug(f"Downloading schema from {location_str}")
            # Entropy Data serves its schemas (e.g. the one with the organization's customization) only with an
            # API key. The key goes only to the platform's host, so a third party serving a schema never sees it.
            on_platform = send_api_key and is_platform_url(location_str, config)
            api_key = _get_api_key_or_none(config) if on_platform else None
            headers = {} if api_key is None else {"x-api-key": api_key}
            # Not following redirects keeps the API key from travelling to another host.
            with ApiSession() as session:
                if public_addresses_only:
                    confine_to_public_addresses(session)
                try:
                    response = bounded_request(
                        session,
                        "GET",
                        location_str,
                        max_response_bytes=MAX_SCHEMA_RESPONSE_BYTES,
                        connect_timeout=Config.resolve(config).get_connect_timeout(),
                        headers=headers,
                        allow_redirects=api_key is None,
                    )
                except requests.RequestException as e:
                    refusal = private_address_refusal(e)
                    raise DataContractException(
                        type="lint",
                        name=f"Reading schema from {location_str}",
                        reason=refusal or f"Cannot read the JSON schema from {location_str}: {e}",
                        engine="datacontract-cli",
                        result=ResultEnum.error,
                    ) from e
            # An error body is JSON, too, and as a schema it would accept every data contract.
            if response.status_code != 200:
                reason = f"Cannot read the JSON schema from {location_str}. Response status is {response.status_code}."
                if on_platform and api_key is None:
                    reason += " Set the environment variable ENTROPY_DATA_API_KEY to read a schema from Entropy Data."
                raise DataContractException(
                    type="lint",
                    name=f"Reading schema from {location_str}",
                    reason=reason,
                    engine="datacontract-cli",
                    result=ResultEnum.error,
                )
            schema = response.json()
        else:
            if not os.path.exists(location):
                raise DataContractException(
                    type="lint",
                    name=f"Reading schema from {location}",
                    reason=f"The file '{location}' does not exist.",
                    engine="datacontract-cli",
                    result=ResultEnum.error,
                )

            logger.debug(f"Loading JSON schema locally at {location}")
            with open(location, "r", encoding="utf-8") as file:
                schema = json.load(file)

    return schema
