import ast
import json
import os
import re
import time
from typing import Any

import key_decode
import certifi
import humanfriendly
import jwt
import requests
import urllib3
from requests.auth import HTTPBasicAuth

from .common import (
    DEPLOYMENT_TARGET,
    INSTANCE,
    RESTRICTED_ID,
    RESTRICTED_LABEL,
    TENANT,
    elapsed_ms,
    get_tenant_configs,
    get_user_configs,
    jupyter_home,
    parse_bool,
    refresh_access_token,
    safe_string,
    save_token,
    tapis_base_url,
    projects_url,
    tapis_service_token
)

from ldap3 import SAFE_SYNC, Connection, Server, Tls
from tornado import web

# TAS configuration:
# base URL for TAS API.
TAS_URL_BASE = os.environ.get("TAS_URL_BASE", "https://tas.tacc.utexas.edu/api/v1")
TAS_ROLE_ACCT = os.environ.get("TAS_ROLE_ACCT", "tas-jetstream")
TAS_ROLE_PASS = os.environ.get("TAS_ROLE_PASS")

LDAP_PASS = os.environ.get("LDAP_PASS")

# Extra setup steps to run (in order) for a given deployment, after the
# shared spawner setup below. Names are resolved at call time via globals()
# so tests can still patch these functions by name.
DEPLOYMENT_HOOKS = {
    "designsafe": ["retrieve_full_ldap_account", "check_user_restricted", "is_user_allowed", "get_tapis_access_data", "get_ldap_data", "set_supplemental_gids", "get_all_configs", "set_selected_image", "set_cpu_mem_limits", "set_spawner_env", "update_ds_env", "get_mounts", "get_licenses", "get_ds_projects"],
    "tacc": ["retrieve_full_ldap_account", "is_user_allowed", "apply_restricted_allocation", "get_tapis_access_data", "get_ldap_data", "set_supplemental_gids", "get_all_configs", "set_selected_image", "set_cpu_mem_limits", "set_spawner_env", "get_mounts"],
    "training": ["apply_training_uid_gid", "get_mounts"]
}


class _UserPrefixedLogger:
    """Wraps a spawner's logger to prefix every message with the username.

    Spawns run concurrently across threads and all log to the same handler,
    so interleaved lines are otherwise impossible to attribute to a user.
    """

    def __init__(self, logger: Any, username: str) -> None:
        self._logger = logger
        self._username = username

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._logger, name)

        def wrapper(msg: Any, *args: Any, **kwargs: Any) -> Any:
            return method(f"[{self._username}] {msg}", *args, **kwargs)

        return wrapper


# Main configuration hook for the KubeSpawner

def hook(spawner: Any) -> None:
    """Sets up the user's notebook server."""
    if not isinstance(spawner.log, _UserPrefixedLogger):
        spawner.log = _UserPrefixedLogger(spawner.log, spawner.user.name)
    spawner.log.info("In main hook function")
    spawner.start_timeout = 60 * 5
    load_spawner_configs(spawner)
    run_deployment_hooks(spawner)


def load_spawner_configs(spawner: Any) -> None:
    """Populate spawner.ldap_groups, spawner.configs, and spawner.user_configs."""
    # Always refetch: the options form (get_notebook_options) is skipped on
    # some spawn paths, e.g. relaunching after a failed spawn.
    spawner.ldap_groups = get_user_ldap_groups(spawner)
    spawner.configs = get_tenant_configs(restricted=is_user_restricted(spawner))
    # Adding this just in case it's not set. User configs can be []
    if not hasattr(spawner, 'user_configs'):
        spawner.user_configs = []
    spawner.log.info(f"👻 tenant configs 👻 {spawner.configs}")
    spawner.log.info(f"👽 user configs 👽 {spawner.user_configs}")
    spawner.log.info(f"😱 user options (from form) 😱 {spawner.user_options}")


def run_deployment_hooks(spawner: Any) -> None:
    """Run the setup steps registered in DEPLOYMENT_HOOKS."""
    for hook_name in DEPLOYMENT_HOOKS.get(DEPLOYMENT_TARGET, []):
        globals()[hook_name](spawner)


def merge_configs(x: dict, y: dict) -> dict:
    """Deep-merge dict x into dict y, combining lists and dicts."""
    merged = {**y}
    for key, value in x.items():
        if key in merged:
            if isinstance(merged[key], list) and isinstance(value, list):
                merged[key] = merged[key] + value
            elif isinstance(merged[key], dict) and isinstance(value, dict):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
        else:
            merged[key] = value
    return merged


def search_ldap(spawner: Any, base: str, filter: str, attributes: list[str] | None = None) -> list:
    response = []
    try:
        tls = Tls(sni="ldap.tacc.utexas.edu", ciphers="DEFAULT@SECLEVEL=1")
        server = Server("ldaps://ldap.tacc.utexas.edu:636", tls=tls, use_ssl=True)
        username = spawner.user.name
        spawner.log.info(f"Calling LDAP bind for user {username}")
        start = time.monotonic()
        conn = Connection(
            server,
            "uid=ldapbind,ou=People,dc=tacc,dc=utexas,dc=edu",
            LDAP_PASS,
            client_strategy=SAFE_SYNC,
            use_referral_cache=False,
            auto_bind=True,
        )
        spawner.log.info(f"LDAP bind returned for user {username} in {elapsed_ms(start)}ms, calling LDAP search")
        start = time.monotonic()
        _, _, response, _ = conn.search(
            search_base=base,
            search_filter=filter,
            attributes=attributes,
        )
        spawner.log.info(f"LDAP search returned for user {username} in {elapsed_ms(start)}ms")
    except Exception as e:
        spawner.log.error(f"Error searching ldap. rsp: {e}")
    return response


def calculate_account(response: list[dict]) -> dict:
    ldap_account = {}
    for k, v in response[0]["attributes"].items():
        if not isinstance(v, list):
            ldap_account[k] = v
        elif len(v) == 1:
            ldap_account[k] = v[0]
        elif len(v) > 1:
            ldap_account[k] = v
        else:
            ldap_account[k] = None
    return ldap_account


def retrieve_full_ldap_account(spawner: Any) -> None:
    response = search_ldap(
        spawner=spawner,
        base='ou=People,dc=tacc,dc=utexas,dc=edu',
        filter=f'(uid={spawner.user.name})',
        attributes=['cn', 'uid', 'gidNumber', 'uidNumber', 'mail', 'givenName', 'destinationIndicator','loginShell',
                'sn', 'host', 'authorizedService', 'objectClass', 'eduPersonPrincipalName']
    )
    if not response:
        return None
    ldap_account = calculate_account(response)
    spawner.ldap_account = ldap_account


def get_user_ldap_groups(spawner: Any) -> list:
    """
    Retrieve user data from LDAP.
    """
    ldap_groups = []

    if DEPLOYMENT_TARGET == 'training':
        return ldap_groups

    try:
        response = search_ldap(
            spawner=spawner,
            base="ou=Groups,dc=tacc,dc=utexas,dc=edu",
            filter=f"(uniqueMember=uid={spawner.user.name},ou=People,dc=tacc,dc=utexas,dc=edu)",
        )
        spawner.log.info(response)
        for entry in response:
            ldap_groups.append(entry['dn'])
    except Exception as e:
        spawner.log.error(f"Did not get data from ldap. rsp: {e}")

    return ldap_groups


def is_user_allowed(spawner: Any) -> None:
    """
    A user is allowed if they have any allocation.
    
    Check response from LDAP to check for any allocation
    Should already have been caught, but double checking doesn't hurt.
    """
    if DEPLOYMENT_TARGET == 'training':
        return
    user = spawner.user.name
    spawner.log.info(f"Check if user has any allocation: {user}")
    if not len(spawner.ldap_groups) > 0:
        spawner.log.error(f"UNAUTHORIZED USER: {spawner.user.name} ATTEMPTING TO ACCESS JUPYTERHUB")
        raise web.HTTPError(403)
    if is_user_restricted(spawner) and DEPLOYMENT_TARGET == 'designsafe':
        spawner.log.error(f"RESTRICTED USER: {spawner.user.name} ATTEMPTING TO ACCESS DS JUPYTERHUB")
        raise web.HTTPError(403)


def check_user_restricted(spawner: Any) -> None:
    if is_user_restricted(spawner):
        raise web.HTTPError(403)


def is_user_restricted(spawner: Any) -> bool:
    """
    If the user is only in the restricted HETDEX project,
    they are given the restricted user configs.
    """
    user = spawner.user.name
    spawner.log.info(f"Check ldap for restricted project for user: {user}")
    results = spawner.ldap_groups
    if results and len(results) == 1:
        pieces = results[0].split(',')
        split_piece = pieces[0].split('=')
        item_id = split_piece[-1]
        if item_id is not None and str(item_id) == RESTRICTED_ID:
            spawner.log.info(f"Found restricted project for user: {user}")
            spawner.extra_labels = {"restrictedProject": RESTRICTED_LABEL}
            return True
    return False


def apply_restricted_allocation(spawner: Any) -> None:
    """TACC-only: if the user's only allocation is the restricted project,
    switch spawner.configs/user_configs to the restricted metadata group.
    
    Will also check for DS and raise 403, because we don't support a restricted
    DesignSafe JupyterHub, so restricted accounts should be booted.
    """
    # TODO -- use spawner.extra_labels to check for restricted project
    restricted = is_user_restricted(spawner)
    spawner.log.info(f"Restricted? {restricted}")

    if restricted:
        spawner.configs = get_tenant_configs(restricted, username=spawner.user.name)
        spawner.log.info(f"spawner configs: {spawner.configs}")
        spawner.user_configs = get_user_configs(spawner.user.name) or []
        spawner.log.info(f"spawner user configs: {spawner.user_configs}")


def apply_training_uid_gid(spawner: Any) -> None:
    """Training instances run every user under uid/gid 100."""
    spawner.uid = 100
    spawner.gid = 100


async def get_notebook_options(spawner: Any) -> str | None:
    """Determine which images should be shown to the user to select."""
    spawner.log.info("Inside the get_notebook_options function")
    # spawner.tas_data = get_tas_user_projects(spawner)
    spawner.ldap_groups = get_user_ldap_groups(spawner)
    is_user_allowed(spawner)

    spawner.configs = get_tenant_configs(restricted=is_user_restricted(spawner))

    spawner.log.info(f"spawner configs: {spawner.configs}")
    spawner.user_configs = get_user_configs(spawner.user.name) or []
    spawner.log.info(f"spawner user configs: {spawner.user_configs}")

    image_options = spawner.configs.get("images", [])

    if spawner.user_configs:
        for item in spawner.user_configs:
            if isinstance(item, dict) and "value" in item:
                images = item["value"].get("images")
                if isinstance(images, list):
                    for image in images:
                        if image not in image_options:
                            image_options += [image]

    image_options = sorted(image_options, key=lambda d: d["display_name"])

    if len(image_options) > 1:
        options = ""
        for image in image_options:
            options += f" <option value='{json.dumps(image)}'> {image.get('display_name', image['name'])} </option>"

        js = """(function(){
            var select_element = document.getElementById('image');
            var value = select_element.value || select_element.options[select_element.selectedIndex].value;
            var value = JSON.parse(value);
            document.getElementById('image_description').innerText = ''
            if ('description' in value) {
                document.getElementById('image_description').innerText = value['description'];
            }
        })()"""

        image_description = '<p id="image_description" style="display: inline-block"> </p>'
        select_size = min(len(image_options), 10)
        select_images = (
            f'<select id="image" name="image" size="{select_size}" class="form-select" '
            f'style="width: 24rem; max-width: 100%; font-size: 1.25rem;" onchange="{js}"> {options} </select>'
        )
        return f"{select_images}{image_description}"
    else:
        return None


async def parse_form_data(formdata: dict, spawner: Any) -> dict:
    spawner.log.info(f"FORM DATA: {formdata}")
    return formdata


def get_tapis_access_data(spawner: Any) -> None:
    """
    Returns the access token and base URL cached in the tapipy file
    """
    token_file = os.path.join(get_user_token_dir(spawner.user.name), ".tapipy")
    spawner.log.info(
        f"spawner looking for token file: {token_file} for user: {spawner.user.name}"
    )
    if not os.path.exists(token_file):
        spawner.log.warning(f"spawner did not find a token file at {token_file}")
        return None
    try:
        data = json.load(open(token_file))
    except ValueError:
        spawner.log.warning("could not ready json from token file")
        return None

    try:
        spawner.access_token = data[0]["token"]
        decoded_data = {}
        # An expired token will fail, so we have to decode unverified
        # Also, nothing here is trusted, so unverified decodes are okay
        try:
            decoded_data = key_decode.decode_unverified(data[0]["token"])
        except Exception as e:
            spawner.log.error(f"Error decoding access token: {e}")

        refresh_data = None
        if "exp" in decoded_data and decoded_data["exp"] < time.time():
            spawner.log.info(
                f"{spawner.user.name} has expired access token, attempting to refresh"
            )
            refresh_data = refresh_access_token(
                data[0]["refresh_token"], spawner.user.name
            )

        if refresh_data:
            spawner.log.info(
                f"Refreshed access token for: {spawner.user.name}, attempting to save and update tapipy files"
            )
            save_token(
                refresh_data["access_token"],
                refresh_data["refresh_token"],
                spawner.user.name,
                refresh_data["created_at"],
                refresh_data["expires_in"],
                refresh_data["expires_at"],
            )
            spawner.access_token = refresh_data["access_token"]
            spawner.refresh_token = refresh_data["refresh_token"]
            try:
                decoded_data = key_decode.decode_unverified(spawner.access_token)
            except Exception as e:
                spawner.log.error(f"Error decoding refreshed access token: {e}")
                decoded_data = {}
        else:
            spawner.refresh_token = data[0]["refresh_token"]

        spawner.url = data[0]["api_server"]

        try:
            refresh_claims = key_decode.decode_unverified(spawner.refresh_token)
        except Exception as e:
            spawner.log.error(f"Error decoding refresh token: {e}")
            refresh_claims = {}
        spawner.log.info(
            f"access token jti: {decoded_data.get('jti', '')}, "
            f"refresh token jti: {refresh_claims.get('jti', '')}, url: {spawner.url}"
        )

    except Exception as e:
        spawner.log.warning(f"errow with token file: {token_file}: {e}")
        return None


def get_ldap_data(spawner: Any) -> None:
    """Get the TACC uid, gid and homedir for this user from the LDAP user obejct."""
    spawner.ldap_gid = None
    try:
        spawner.ldap_uid = spawner.ldap_account['uidNumber']
        spawner.ldap_gid = spawner.ldap_account['gidNumber']
        spawner.init_gid = spawner.ldap_account['gidNumber']
        spawner.homedir = f"{spawner.ldap_account['destinationIndicator']}/{spawner.user.name}"
    except Exception as e:
        spawner.log.error(
            f"Error setting spawner ldap attributes: {e}"
        )
        return

    # if the instance has a configured TAS_GID to use we will use that; otherwise,
    # we fall back on using the user's uid as the gid, which is (almost) always safe)
    if not spawner.ldap_gid:
        spawner.ldap_gid = spawner.configs.get("gid", spawner.ldap_uid)
    spawner.log.info(f"Setting the following LDAP data: uid:{spawner.ldap_uid} gid:{spawner.ldap_gid}")

    if not spawner.ldap_uid or not spawner.ldap_gid:
        raise web.HTTPError(403)
    spawner.uid = int(spawner.ldap_uid)
    spawner.gid = int(spawner.ldap_gid)


def get_gids_from_groups(ldap_groups: list) -> list:
    """Derive the user's supplemental gids from their LDAP group membership."""
    gids = []
    for raw_dn in ldap_groups:
        group = raw_dn.split(",")[0].split("=")[-1]
        try:
            gids.append(int(group.split("-")[1]))
        except (IndexError, ValueError):
            continue

    return gids

def set_supplemental_gids(spawner: Any) -> None:
    """Set supplemental GIDS extracted from group DN's"""
    gids = get_gids_from_groups(spawner.ldap_groups)

    if gids:
        spawner.supplemental_gids = gids


def get_user_token_dir(username: str) -> str:
    return os.path.join("/tapis/jupyter/tokens", INSTANCE, TENANT, username)


def get_mounts(spawner: Any) -> None:
    safe_username = safe_string(spawner.user.name).lower()
    safe_tenant = safe_string(TENANT).lower()
    safe_instance = safe_string(INSTANCE).lower()
    tapipy_safe_name = f"{safe_username}-{safe_tenant}-{safe_instance}-jhub-tapipy"
    current_safe_name = f"{safe_username}-{safe_tenant}-{safe_instance}-jhub-current"

    spawner.init_containers = [
        {
            "name": "rw-configmap-workaround",
            "image": "busybox",
            "command": [
                "/bin/sh",
                "-c",
                "cp -r /tapis_data/.tapipy /tapis_data_rw/.tapipy && cp -r /tapis_data/current /tapis_data_rw/current && ls -lah /tapis_data_rw && cat /tapis_data_rw/current/current && chmod -R 777 /tapis_data_rw && ls -lah /tapis_data_rw",
            ],
            "volumeMounts": [
                {
                    "mountPath": "/tapis_data/.tapipy",
                    "name": f"{tapipy_safe_name}-configmap",
                    "subPath": ".tapipy",
                },
                {
                    "mountPath": "/tapis_data/current",
                    "name": f"{current_safe_name}-configmap",
                    "subPath": "current",
                },
                {
                    "mountPath": "/tapis_data_rw/.tapipy",
                    "name": tapipy_safe_name,
                    "subPath": ".tapipy",
                },
                {
                    "mountPath": "/tapis_data_rw/current",
                    "name": current_safe_name,
                    "subPath": "current",
                },
            ],
        }
    ]

    spawner.volumes = [
        {
            "name": f"{tapipy_safe_name}-configmap",
            "configMap": {"name": tapipy_safe_name, "defaultMode": 0o0777},
        },
        {
            "name": f"{current_safe_name}-configmap",
            "configMap": {"name": current_safe_name, "defaultMode": 0o0777},
        },
        {
            "name": tapipy_safe_name,
            "emptyDir": {},
        },
        {
            "name": current_safe_name,
            "emptyDir": {},
        },
    ]
    spawner.volume_mounts = [
        {
            "mountPath": "/etc/.tapipy",
            "name": tapipy_safe_name,
            "subPath": ".tapipy/.tapipy",
        },
        {
            "mountPath": f"{jupyter_home}/.tapis-token",
            "name": current_safe_name,
            "subPath": "current",
        },
    ]

    volume_mounts = spawner.configs.get("volume_mounts")
    for item in spawner.user_configs:
        if item["value"].get("volume_mounts"):
            volume_mounts += [
                x for x in item["value"]["volume_mounts"] if x not in volume_mounts
            ]

    template_vars = {
        "username": spawner.user.name,
        "tenant_id": TENANT,
    }

    if hasattr(spawner, "homedir"):
        template_vars["homedir"] = spawner.homedir

    symlink_commands = []

    if len(volume_mounts):
        for item in volume_mounts:
            path = item["path"].format(**template_vars)

            # volume names must consist of lower case alphanumeric characters or '-',
            # and must start and end with an alphanumeric character (e.g. 'my-name',  or '123-abc',
            # regex used for validation is '[a-z0-9]([-a-z0-9]*[a-z0-9])?')
            if item["mountPath"][-1] == "/":
                item["mountPath"] = item["mountPath"][:-1]
            vol_name = re.sub(
                r"([^a-z0-9-\s]+?)", "", item["mountPath"].split("/")[-1].lower()
            )

            vol = {"path": path, "readOnly": parse_bool(item["readOnly"])}
            if item["type"] == "nfs":
                vol["server"] = item["server"]

            spawner.volumes.append({"name": vol_name, item["type"]: vol})

            spawner.volume_mounts.append(
                {"mountPath": item["mountPath"], "name": vol_name}
            )

            for extra in item.get("extra_mounts", []):
                spawner.volume_mounts.append({"name": vol_name, **extra})

            for link in item.get("symlinks", []):
                target = f"{item['mountPath']}/{link['target']}"
                link_path = link["link"]
                symlink_commands.append(f'ln -sfn "{target}" "{link_path}"')

        spawner.log.info(f"volumes: {spawner.volumes}")
        spawner.log.info(f"volume_mounts: {spawner.volume_mounts}")

    if symlink_commands:
        spawner.lifecycle_hooks = {
            "postStart": {
                "exec": {"command": ["/bin/sh", "-c", " && ".join(symlink_commands)]}
            }
        }


def get_ds_projects(spawner: Any) -> None:
    """Mount DesignSafe projects from Corral."""
    spawner.host_projects_root_dir = spawner.configs.get("host_projects_root_dir")
    spawner.container_projects_root_dir = spawner.configs.get("container_projects_root_dir")
    spawner.network_storage = spawner.configs.get("network_storage")
    spawner.write_uuid = spawner.configs.get("write_uuid")
    spawner.write_path = spawner.configs.get("write_path")

    if not spawner.host_projects_root_dir or not spawner.container_projects_root_dir:
        spawner.log.info(f"No host/container projects root dir configured: {spawner.configs}")
        return
    if not spawner.access_token or not spawner.url:
        spawner.log.info("No access_token or url — skipping get_projects")
        return

    try:
        headers = {"x-tapis-token": spawner.access_token}
        spawner.log.info(f"Calling DesignSafe projects API for user {spawner.user.name}")
        start = time.monotonic()
        rsp = requests.get(f"{projects_url}/api/projects/v2", headers=headers)
        spawner.log.info(f"DesignSafe projects API returned for user {spawner.user.name} in {elapsed_ms(start)}ms")
        data = rsp.json()
        projects = data.get("result")
        spawner.log.info(f"service returned projects: {projects}")
    except Exception as e:
        spawner.log.warning(f"Exception calling /projects for {spawner.user.name}: {e}")
        return

    try:
        spawner.log.info(f"Found {len(projects)} projects")
    except TypeError:
        spawner.log.error(f"Projects data has no length. response: {rsp}, data: {data}")
        return

    for project in projects:
        uuid = project.get("uuid")
        if not uuid:
            spawner.log.warning(f"No uuid for project: {project}")
            continue
        project_id = project.get("value", {}).get("projectId")
        if not project_id:
            spawner.log.warning(f"No projectId for project: {project}")
            continue

        server = spawner.network_storage
        mount_path = f"{spawner.container_projects_root_dir}/{project_id}"
        path = f"{spawner.host_projects_root_dir}/{uuid}"

        write_uuid = spawner.write_uuid
        write_path = spawner.write_path
        if uuid == write_uuid:
            path = write_path
            server = server

        spawner.volumes.append({
            "name": f"project-{safe_string(uuid).lower()}",
            "nfs": {"server": server, "path": path, "readOnly": False},
        })
        spawner.volume_mounts.append({
            "mountPath": mount_path,
            "name": f"project-{safe_string(uuid).lower()}",
        })

    spawner.log.info(spawner.volumes)
    spawner.log.info(spawner.volume_mounts)


def get_licenses(spawner: Any) -> None:
    """Fetch MATLAB and LSDYNA licenses."""
    if not spawner.access_token:
        spawner.log.info("No access_token — skipping get_licenses")
        return

    headers = {"x-tapis-token": tapis_service_token}

    for license_type, env_key in [("MATLAB", "MATLAB_LICENSE"), ("LSDYNA", "LSDYNA_LICENSE")]:
        url = f"{projects_url}/api/licenses/{license_type}/?username={spawner.user.name}"
        spawner.log.info(f"Fetching {license_type} license from {url}")
        try:
            start = time.monotonic()
            rsp = requests.get(url, headers=headers)
            spawner.log.info(f"DesignSafe {license_type} license API returned for user {spawner.user.name} in {elapsed_ms(start)}ms")
            data = rsp.json()
            spawner.log.info(f"{license_type} license data: {data}")
            spawner.environment[env_key] = data["license"]
        except Exception as e:
            spawner.log.warning(f"Exception fetching {license_type} license for {spawner.user.name}: {e}")


def update_ds_env(spawner: Any) -> None:
    """DesignSafe Only: Update env to include mlm license file"""
    spawner.environment["MLM_LICENSE_FILE"] = spawner.configs.get("mlm_license_file", "")


def get_all_configs(spawner: Any) -> None:
    # Retrieve all of the configs and merge them together
    spawner.extra_pod_config = spawner.configs.get("extra_pod_config", {})
    spawner.extra_container_config = spawner.configs.get("extra_container_config", {})
    spawner.extra_resource_guarantees = spawner.configs.get("extra_resource_guarantees", {})
    spawner.extra_resource_limits = spawner.configs.get("extra_resource_limits", {})

    if len(spawner.user_configs) > 0:
        for user_conf in spawner.user_configs:
            conf_value = user_conf.get("value", user_conf)
            if "extra_pod_config" in conf_value:
                spawner.extra_pod_config = merge_configs(
                    conf_value["extra_pod_config"], spawner.extra_pod_config
                )
            if "extra_resource_guarantees" in conf_value:
                spawner.extra_resource_guarantees = merge_configs(
                    conf_value["extra_resource_guarantees"], spawner.extra_resource_guarantees
                )
            if "extra_resource_limits" in conf_value:
                spawner.extra_resource_limits = merge_configs(
                    conf_value["extra_resource_limits"], spawner.extra_resource_limits
                )


def set_cpu_mem_limits(spawner: Any) -> None:
    # Find highest available limit between tenant/user/group configs and set env variables
    tenant_mem_limit = spawner.configs.get("mem_limit")
    mem_limits = {tenant_mem_limit: humanfriendly.parse_size(tenant_mem_limit)}
    cpu_limits = [spawner.configs.get("cpu_limit")]
    for item in spawner.user_configs:
        mem_limit = item["value"].get("mem_limit")
        cpu_limit = item["value"].get("cpu_limit")
        if mem_limit:
            mem_limits.update({mem_limit: humanfriendly.parse_size(mem_limit)})
        if cpu_limit:
            cpu_limits.append(cpu_limit)
    spawner.log.info(f"available limits -- mem: {mem_limits} cpu:{cpu_limits}")
    spawner.mem_limit = max(mem_limits, key=lambda k: mem_limits[k])
    spawner.cpu_limit = float(max(cpu_limits, key=float))
    # Set the guarantees really low because when None or 0,
    # it sets a resource request for an amount equal to the limit
    spawner.mem_guarantee = ".001K"
    spawner.cpu_guarantee = float(0.001)


def set_selected_image(spawner: Any) -> None:
    # only 1 image option, so we can skip the form
    if len(spawner.configs.get("images")) == 1:
        spawner.image = spawner.configs.get("images")[0]["name"]
    else:
        image_options = spawner.configs.get("images")
        spawner.log.info(f"Verifiying image: {image_options}")
        user_configs = spawner.user_configs
        spawner.log.info(f"User configs: {user_configs}")
        for item in spawner.user_configs:
            spawner.log.info(f"Item: {item}")
            for image in item.get("value", {}).get("images") or []:
                spawner.log.info(f"Image: {image}")
                image_options.append(image)
        user_options = spawner.user_options
        spawner.log.info(f"User options: {user_options}")
        try:
            image = json.loads(spawner.user_options["image"][0])
        except ValueError:
            image = ast.literal_eval(spawner.user_options["image"][0])
        spawner.log.info(f"Image: {image}")

        try:
            spawner.log.info(f"Checking user options: image-{image} against metadata: {image_options}")
            next(
                option
                for option in image_options
                if option["name"] == image["name"]
                and option["display_name"] == image["display_name"]
            )
        except Exception as e:
            spawner.log.error(
                f"{spawner.user.name} user options not allowed. selected options {spawner.user_options}. allowed options {image_options}. got an error:{e}"
            )
            raise web.HTTPError(403)

        spawner.image = image["name"]
        spawner.log.info(image)
        spawner.log.info(spawner.extra_pod_config)
        if image.get("extra_pod_config"):
            merge_configs(image["extra_pod_config"], spawner.extra_pod_config)
        if image.get("extra_container_config"):
            merge_configs(image["extra_container_config"], spawner.extra_pod_config)
        spawner.notebook_dir = image.get("notebook_dir", "")


def get_num_threads(spawner: Any) -> str:
    num_threads = "1"

    try:
        num_threads = str(max(1, int(float(spawner.cpu_limit))))
    except Exception as e:
        spawner.log.info(f"Error setting num threads: {e}")

    return num_threads


def set_spawner_env(spawner: Any) -> None:
    user = spawner.user.name
    uid = str(spawner.uid)
    gid = str(spawner.gid)

    # Convert spawner.cpu_limit to integer string
    num_threads = get_num_threads(spawner)

    env = {
        "MKL_NUM_THREADS": num_threads,
        "NUMEXPR_NUM_THREADS": num_threads,
        "OMP_NUM_THREADS": num_threads,
        "OPENBLAS_NUM_THREADS": num_threads,
        "SCINCO_JUPYTERHUB_IMAGE": spawner.image,
        "HUB_USER": user,
        "HUB_UID": uid,
        "HUB_GID": gid,
    }

    spawner.environment = env
