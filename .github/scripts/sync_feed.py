#!/usr/bin/env python3
"""Mirror update feeds of desktop apps into GitHub Releases.

One feed maps to one fixed release tag (`<feed-id>-latest`). Each run:
  * fetches the upstream update manifest
  * skips when the release already carries the same version and current repo URL
  * downloads all artifacts, checks sha512/size, mirrors optional `.blockmap`
  * rewrites every artifact URL in the manifest to the fixed GitHub Release tag
  * uploads new artifacts first, then replaces `manifest.yml`
  * deletes assets from older versions and legacy versioned releases

Environment variables:
  REPO              owner/repo (GitHub Actions: ${{ github.repository }})
  GITHUB_TOKEN      token with contents: write
  FEED_ID           feed id, e.g. zcode / dpsk
  FEED_NAME         display name, e.g. ZCode Desktop
  FEED_MANIFEST_URL upstream manifest URL
  TAG               fixed release tag (default: <FEED_ID>-latest)
  FEED_BASE_URL     optional base for relative artifact URLs
"""

import base64
import hashlib
import os
import re
import shutil
import sys
import time
import urllib.parse

import requests
import yaml

USER_AGENT = "Feed-Mirror/1.0"
API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
UPLOAD = os.environ.get("GITHUB_UPLOAD_URL", "https://uploads.github.com").rstrip("/")
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
REPO = os.environ.get("REPO", "").strip()

SESSION = requests.Session()
SESSION.headers.update(
    {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
)
if TOKEN:
    SESSION.headers["Authorization"] = f"Bearer {TOKEN}"


def log(message):
    print(message, flush=True)


def env_required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"missing required environment variable: {name}")
    return value


def api_url(path):
    return f"{API}/repos/{REPO}{path}"


def ensure_ok(resp, what):
    if not resp.ok:
        raise RuntimeError(f"{what} failed: HTTP {resp.status_code}: {resp.text[:500]}")


def parse_manifest(text, label):
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SystemExit(f"{label}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"{label}: manifest root is not a mapping")
    return data


def manifest_version(data, label):
    version = str(data.get("version", "")).strip()
    if not version:
        raise SystemExit(f"{label}: manifest has no version")
    return version


def fetch_upstream(url):
    last_error = None
    for attempt in range(1, 4):
        try:
            resp = requests.get(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/x-yaml,text/yaml,text/plain,*/*",
                },
                timeout=120,
            )
            if resp.status_code == 200:
                return resp.text
            last_error = f"HTTP {resp.status_code}: {resp.text[:500]}"
        except requests.RequestException as exc:
            last_error = str(exc)
        log(f"manifest fetch attempt {attempt} failed: {last_error}")
        time.sleep(2 * attempt)
    raise RuntimeError(f"failed to fetch manifest {url}: {last_error}")


def get_release(tag):
    resp = SESSION.get(
        api_url(f"/releases/tags/{urllib.parse.quote(tag, safe='')}"), timeout=60
    )
    if resp.status_code == 404:
        return None
    ensure_ok(resp, f"get release {tag}")
    return resp.json()


def list_releases():
    releases = []
    page = 1
    while True:
        resp = SESSION.get(
            api_url("/releases"), params={"per_page": 100, "page": page}, timeout=60
        )
        ensure_ok(resp, "list releases")
        batch = resp.json()
        if not batch:
            break
        releases.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return releases


def ensure_release(tag, feed_name, version, release):
    name = f"{feed_name} mirror {version}"
    body = f"Mirror of {feed_name} {version} update feed."
    if release is None:
        resp = SESSION.post(
            api_url("/releases"),
            json={
                "tag_name": tag,
                "name": name,
                "body": body,
                "draft": False,
                "prerelease": False,
            },
            timeout=60,
        )
        ensure_ok(resp, f"create release {tag}")
        return resp.json()

    resp = SESSION.patch(
        api_url(f"/releases/{release['id']}"),
        json={"name": name, "body": body},
        timeout=60,
    )
    ensure_ok(resp, f"update release {tag}")
    return resp.json()


def delete_asset(asset):
    resp = SESSION.delete(api_url(f"/releases/assets/{asset['id']}"), timeout=60)
    if resp.status_code not in (204, 404):
        ensure_ok(resp, f"delete asset {asset.get('name')}")


def delete_tag_ref(tag):
    encoded = urllib.parse.quote(tag, safe="")
    resp = SESSION.delete(api_url(f"/git/refs/tags/{encoded}"), timeout=60)
    if resp.status_code not in (204, 404, 422):
        ensure_ok(resp, f"delete tag {tag}")


def upload_asset(release_id, path, name):
    size = os.path.getsize(path)
    log(f"  uploading {name} ({size} bytes)")
    url = f"{UPLOAD}/repos/{REPO}/releases/{release_id}/assets"
    with open(path, "rb") as fh:
        resp = SESSION.post(
            url,
            params={"name": name},
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
            },
            data=fh,
            timeout=(30, 1800),
        )
    ensure_ok(resp, f"upload asset {name}")


def cleanup_legacy_releases(feed_id, keep_tag):
    prefix = f"{feed_id}-"
    for release in list_releases():
        tag = release.get("tag_name", "")
        if tag.startswith(prefix) and tag != keep_tag:
            log(f"[{feed_id}] deleting legacy release: {tag}")
            resp = SESSION.delete(api_url(f"/releases/{release['id']}"), timeout=60)
            if resp.status_code not in (204, 404):
                ensure_ok(resp, f"delete release {tag}")
            delete_tag_ref(tag)


def download_file(url, dest):
    last_error = None
    for attempt in range(1, 3):
        tmp = dest + ".part"
        try:
            with requests.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
                stream=True,
                timeout=(30, 300),
            ) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                with open(tmp, "wb") as fh:
                    for chunk in resp.iter_content(1024 * 1024):
                        if chunk:
                            fh.write(chunk)
            os.replace(tmp, dest)
            return
        except Exception as exc:  # retry once for flaky CDNs
            last_error = exc
            if os.path.exists(tmp):
                os.remove(tmp)
            log(f"  download attempt {attempt} failed: {exc}")
            time.sleep(2 * attempt)
    raise RuntimeError(f"download failed {url}: {last_error}")


def try_download_blockmap(abs_url, asset_name, out_dir, used_names):
    """Mirror optional <artifact>.blockmap used for differential updates."""
    if not abs_url.lower().endswith(".exe"):
        return
    bm_name = asset_name + ".blockmap"
    if bm_name in used_names:
        return
    bm_url = abs_url + ".blockmap"
    try:
        with requests.get(
            bm_url,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
            stream=True,
            timeout=(30, 120),
        ) as resp:
            if resp.status_code != 200:
                log(f"  no blockmap ({bm_url}: HTTP {resp.status_code})")
                return
            content_type = resp.headers.get("Content-Type", "").lower()
            if "text/html" in content_type:
                log(f"  no blockmap ({bm_url}: unexpected content-type {content_type})")
                return
            dest = os.path.join(out_dir, bm_name)
            with open(dest, "wb") as fh:
                for chunk in resp.iter_content(1024 * 1024):
                    if chunk:
                        fh.write(chunk)
        used_names.add(bm_name)
        log(f"  blockmap saved: {bm_name} ({os.path.getsize(dest)} bytes)")
    except Exception as exc:  # blockmap is optional
        log(f"  blockmap skipped ({bm_url}: {exc})")


def collect_targets(data):
    """Return (container, key, raw_url) for every artifact URL in manifest."""
    targets = []

    if isinstance(data.get("files"), list) and data["files"]:
        for entry in data["files"]:
            if not isinstance(entry, dict):
                continue
            if "url" in entry:
                targets.append((entry, "url", str(entry["url"])))
            elif "path" in entry:
                targets.append((entry, "path", str(entry["path"])))

    # Upstream manifests often duplicate files[0].url at top level `path`;
    # rewrite it too so no origin CDN URL is left in the mirrored manifest.
    if isinstance(data.get("path"), str) and data["path"].strip():
        targets.append((data, "path", data["path"]))

    packages = data.get("packages")
    if isinstance(packages, dict):
        for info in packages.values():
            if not isinstance(info, dict):
                continue
            if "path" in info:
                targets.append((info, "path", str(info["path"])))
            elif "url" in info:
                targets.append((info, "url", str(info["url"])))

    return targets


def sha512_b64(path):
    digest = hashlib.sha512()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode()


def pick_asset_name(abs_url, used_names):
    path = urllib.parse.urlparse(abs_url).path
    name = os.path.basename(urllib.parse.unquote(path)) or "artifact"
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    base, ext = os.path.splitext(name)
    candidate = name
    index = 1
    while candidate in used_names:
        index += 1
        candidate = f"{base}-{index}{ext}"
    used_names.add(candidate)
    return candidate


def rewrite_and_download(data, tag, feed_manifest_url, out_dir):
    base_url = os.environ.get("FEED_BASE_URL", "").strip()
    if not base_url:
        parts = urllib.parse.urlsplit(feed_manifest_url)
        base_url = f"{parts.scheme}://{parts.netloc}/"

    targets = collect_targets(data)
    if not targets:
        raise SystemExit("manifest has neither files[] nor path")

    downloaded = {}
    used_names = {"manifest.yml"}

    for container, key, raw_url in targets:
        abs_url = urllib.parse.urljoin(base_url, raw_url)
        if abs_url in downloaded:
            asset_name, local_path = downloaded[abs_url]
        else:
            asset_name = pick_asset_name(abs_url, used_names)
            local_path = os.path.join(out_dir, asset_name)
            log(f"* downloading {abs_url} -> {local_path}")
            download_file(abs_url, local_path)
            log(f"  saved {os.path.getsize(local_path)} bytes")
            try_download_blockmap(abs_url, asset_name, out_dir, used_names)
            downloaded[abs_url] = (asset_name, local_path)

        sha512 = container.get("sha512")
        if isinstance(sha512, str) and sha512.strip():
            actual = sha512_b64(local_path)
            if actual != sha512.strip():
                raise SystemExit(
                    f"sha512 mismatch for {abs_url}: expected {sha512}, got {actual}"
                )
            log("  sha512 ok")

        expected_size = container.get("size")
        if (
            isinstance(expected_size, int)
            and expected_size > 0
            and os.path.getsize(local_path) != expected_size
        ):
            raise SystemExit(
                f"size mismatch for {abs_url}: expected {expected_size}, "
                f"got {os.path.getsize(local_path)}"
            )

        new_url = (
            f"https://github.com/{REPO}/releases/download/{tag}/"
            f"{urllib.parse.quote(asset_name)}"
        )
        container[key] = new_url
        log(f"  rewrite {key}: {raw_url} -> {new_url}")


def cmd_sync():
    feed_id = env_required("FEED_ID")
    feed_name = os.environ.get("FEED_NAME", "").strip() or feed_id
    manifest_url = env_required("FEED_MANIFEST_URL")
    tag = os.environ.get("TAG", "").strip() or f"{feed_id}-latest"
    if not REPO:
        raise SystemExit("missing required environment variable: REPO")

    upstream_text = fetch_upstream(manifest_url)
    log(f"--- [{feed_id}] upstream manifest (first 4000 chars) ---")
    log(upstream_text[:4000].rstrip())
    log("--- end ---")
    upstream = parse_manifest(upstream_text, "upstream manifest")
    version = manifest_version(upstream, "upstream manifest")
    log(f"[{feed_id}] upstream version: {version}")

    release = get_release(tag)
    if release is not None:
        manifest_asset = next(
            (a for a in release.get("assets", []) if a.get("name") == "manifest.yml"),
            None,
        )
        if manifest_asset is not None:
            resp = SESSION.get(
                manifest_asset["url"],
                headers={"Accept": "application/octet-stream"},
                timeout=120,
            )
            if resp.status_code == 200:
                current = None
                try:
                    current = yaml.safe_load(resp.text)
                except yaml.YAMLError:
                    pass
                current_version = (
                    str(current.get("version", "")).strip()
                    if isinstance(current, dict)
                    else ""
                )
                expected_prefix = (
                    f"https://github.com/{REPO}/releases/download/{tag}/"
                )
                repo_url_ok = expected_prefix in resp.text
                if current_version == version and repo_url_ok:
                    log(
                        f"[{feed_id}] version {version} already mirrored with "
                        "current repo URLs; skipping"
                    )
                    return
                log(
                    f"[{feed_id}] rebuild needed "
                    f"(mirrored={current_version or '?'}, upstream={version}, "
                    f"repo_url_ok={repo_url_ok})"
                )
            else:
                log(
                    f"[{feed_id}] existing manifest.yml download failed "
                    f"(HTTP {resp.status_code}); rebuilding"
                )

    out_dir = "dist"
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)

    rewrite_and_download(upstream, tag, manifest_url, out_dir)
    manifest_path = os.path.join(out_dir, "manifest.yml")
    with open(manifest_path, "w", encoding="utf-8", newline="\n") as fh:
        yaml.safe_dump(
            upstream,
            fh,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        )
    log(f"wrote {manifest_path}")

    release = ensure_release(tag, feed_name, version, release)
    release_id = release["id"]
    existing_assets = {
        asset["name"]: asset for asset in release.get("assets", [])
    }

    # Upload non-manifest artifacts first, then replace manifest.yml, so the
    # previous manifest stays valid until the new artifacts are in place.
    artifact_names = sorted(
        name for name in os.listdir(out_dir) if name != "manifest.yml"
    )
    for name in artifact_names + ["manifest.yml"]:
        path = os.path.join(out_dir, name)
        old_asset = existing_assets.pop(name, None)
        if old_asset is not None:
            delete_asset(old_asset)
        upload_asset(release_id, path, name)

    keep_names = set(artifact_names) | {"manifest.yml"}
    latest = get_release(tag)
    if latest is not None:
        for asset in latest.get("assets", []):
            if asset.get("name") not in keep_names:
                log(f"[{feed_id}] deleting old asset: {asset.get('name')}")
                delete_asset(asset)

    cleanup_legacy_releases(feed_id, tag)
    log(f"[{feed_id}] synced version {version} -> {tag}")


def main():
    if len(sys.argv) != 2 or sys.argv[1] != "sync":
        raise SystemExit("usage: sync_feed.py sync")
    cmd_sync()


if __name__ == "__main__":
    main()
