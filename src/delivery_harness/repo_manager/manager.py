"""Manages a dedicated Git repository, GitHub App authentication, and issue tracker per product."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class GitHubApiError(RuntimeError):
    """Raised when a GitHub REST API request returns an HTTP error status."""

    def __init__(self, status_code: int, message: str) -> None:
        self.code = status_code
        super().__init__(f"GitHub API HTTP {status_code}: {message}")


class ProductRepoManager:
    """Creates, commits, and publishes a dedicated GitHub repository per product as a GitHub App."""

    def __init__(
        self,
        repos_root: Path,
        github_org: str = "",
        github_token: str = "",
        github_app_id: str = "",
        github_app_installation_id: str = "",
        github_app_private_key_path: str = "",
        github_app_private_key: str = "",
        api_base_url: str = "https://api.github.com",
    ) -> None:
        self.repos_root = repos_root
        self.repos_root.mkdir(parents=True, exist_ok=True)
        self.github_org = github_org.strip()
        self.github_token = github_token.strip()
        self.github_app_id = github_app_id.strip()
        self.github_app_installation_id = github_app_installation_id.strip()
        self.github_app_private_key_path = github_app_private_key_path.strip()
        self.github_app_private_key = github_app_private_key.strip()
        self.api_base_url = api_base_url.rstrip("/")

        self._git_bin = shutil.which("git")
        self._openssl_bin = shutil.which("openssl")

        # Cached GitHub App installation token (expires every 60 minutes)
        self._cached_install_token: str = ""
        self._cached_token_expires_at: float = 0.0
        self._resolved_installation_id: str = self.github_app_installation_id
        self._bot_name: str = "verified-delivery-harness[bot]"
        self._bot_email: str = "verified-delivery-harness[bot]@users.noreply.github.com"
        self._bot_identity_resolved: bool = False

    def _load_private_key_pem(self) -> str:
        if self.github_app_private_key:
            return self.github_app_private_key.replace("\\n", "\n")
        if self.github_app_private_key_path:
            key_path = Path(self.github_app_private_key_path).expanduser()
            if key_path.exists():
                return key_path.read_text(encoding="utf-8")
        for search_dir in (Path("."), Path("data"), Path.home()):
            if search_dir.exists():
                pems = sorted(search_dir.glob("*.pem"))
                if pems:
                    return pems[0].read_text(encoding="utf-8")
        return ""

    def _has_github_app_credentials(self) -> bool:
        return bool(self.github_app_id and self._load_private_key_pem())

    def _is_github_enabled(self) -> bool:
        return bool(self.github_org and (self._has_github_app_credentials() or self.github_token))

    def _build_app_jwt(self) -> str:
        """Generates a short-lived RS256 JWT (9 min) to authenticate as the GitHub App."""
        pem = self._load_private_key_pem()
        if not self.github_app_id or not pem:
            raise RuntimeError("GITHUB_APP_ID and GitHub App private key are required to mint a JWT.")

        now = int(time.time())
        header = {"alg": "RS256", "typ": "JWT"}
        payload = {
            "iat": now - 60,  # backdate 60s for clock skew
            "exp": now + (9 * 60),  # GitHub maximum is 10 minutes
            "iss": self.github_app_id,
        }
        signing_input = (
            f"{_b64url_encode(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
            f"{_b64url_encode(json.dumps(payload, separators=(',', ':')).encode('utf-8'))}"
        ).encode("ascii")

        try:
            from cryptography.hazmat.primitives import hashes, serialization  # type: ignore
            from cryptography.hazmat.primitives.asymmetric import padding  # type: ignore

            private_key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
            signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
            return f"{signing_input.decode('ascii')}.{_b64url_encode(signature)}"
        except ImportError:
            pass

        if not self._openssl_bin:
            raise RuntimeError(
                "Neither 'cryptography' Python package nor 'openssl' CLI is available to sign GitHub App RS256 JWT."
            )

        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=True) as tmp_key:
            tmp_key.write(pem)
            tmp_key.flush()
            sign_proc = subprocess.run(
                [self._openssl_bin, "dgst", "-sha256", "-sign", tmp_key.name],
                input=signing_input,
                capture_output=True,
                check=True,
            )
            signature = sign_proc.stdout
        return f"{signing_input.decode('ascii')}.{_b64url_encode(signature)}"

    def _github_api(
        self,
        method: str,
        path: str,
        *,
        bearer_token: str,
        body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = f"{self.api_base_url}{path}"
        raw_bytes = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "verified-delivery-harness",
        }
        if raw_bytes is not None:
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=raw_bytes, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                text = resp.read().decode("utf-8")
                return json.loads(text) if text.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise GitHubApiError(exc.code, err_body or str(exc.reason)) from None

    def _resolve_bot_identity(self, app_jwt: str) -> None:
        if self._bot_identity_resolved:
            return
        try:
            app_info = self._github_api("GET", "/app", bearer_token=app_jwt)
            slug = str(app_info.get("slug") or "").strip()
            app_num_id = str(app_info.get("id") or self.github_app_id).strip()
            if slug:
                self._bot_name = f"{slug}[bot]"
                self._bot_email = f"{app_num_id}+{slug}[bot]@users.noreply.github.com"
        except Exception:
            pass
        finally:
            self._bot_identity_resolved = True

    def _resolve_installation_id(self, app_jwt: str) -> str:
        if self._resolved_installation_id:
            return self._resolved_installation_id

        for lookup_path in (
            f"/orgs/{self.github_org}/installation",
            f"/users/{self.github_org}/installation",
        ):
            try:
                inst = self._github_api("GET", lookup_path, bearer_token=app_jwt)
                if inst.get("id"):
                    self._resolved_installation_id = str(inst["id"])
                    return self._resolved_installation_id
            except GitHubApiError as exc:
                if exc.code == 404:
                    continue
                raise

        installations = self._github_api("GET", "/app/installations", bearer_token=app_jwt)
        if isinstance(installations, list):
            for item in installations:
                acct = (item.get("account") or {}).get("login", "")
                if acct.lower() == self.github_org.lower() and item.get("id"):
                    self._resolved_installation_id = str(item["id"])
                    return self._resolved_installation_id
            if installations and installations[0].get("id"):
                self._resolved_installation_id = str(installations[0]["id"])
                return self._resolved_installation_id

        raise RuntimeError(
            f"Could not find a GitHub App installation for '{self.github_org}'. "
            "Install the GitHub App on your organization or set GITHUB_APP_INSTALLATION_ID."
        )

    def _get_installation_token(self) -> str:
        """Returns an active GitHub App Installation Token (ghs_...), auto-refreshing before 1-hour expiry."""
        if not self._has_github_app_credentials():
            return self.github_token

        if self._cached_install_token and time.time() < (self._cached_token_expires_at - 300):
            return self._cached_install_token

        app_jwt = self._build_app_jwt()
        self._resolve_bot_identity(app_jwt)
        inst_id = self._resolve_installation_id(app_jwt)

        token_resp = self._github_api(
            "POST",
            f"/app/installations/{inst_id}/access_tokens",
            bearer_token=app_jwt,
            body={},
        )
        token = str(token_resp["token"])
        expires_at_iso = str(token_resp.get("expires_at") or "")
        if expires_at_iso:
            parsed_exp = dt.datetime.fromisoformat(expires_at_iso.replace("Z", "+00:00"))
            self._cached_token_expires_at = parsed_exp.timestamp()
        else:
            self._cached_token_expires_at = time.time() + 3300

        self._cached_install_token = token
        return token

    @staticmethod
    def _safe_repo_name(product_id: str) -> str:
        return "".join(c if c.isalnum() or c in "-_" else "_" for c in product_id)

    def repo_dir(self, product_id: str) -> Path:
        return self.repos_root / self._safe_repo_name(product_id)

    def repo_url(self, product_id: str) -> str:
        safe_id = self._safe_repo_name(product_id)
        if self.github_org:
            return f"https://github.com/{self.github_org}/{safe_id}"
        return f"file://{self.repo_dir(product_id).resolve()}"

    def _ensure_remote_github_repo(self, repo_name: str, token: str, *, auto_init: bool = False) -> None:
        """Creates the repository under the GitHub App installation if it does not already exist."""
        try:
            self._github_api("GET", f"/repos/{self.github_org}/{repo_name}", bearer_token=token)
            return
        except GitHubApiError as exc:
            if exc.code != 404:
                raise

        payload = {
            "name": repo_name,
            "private": False,
            "auto_init": auto_init,
            "description": f"Autonomously synthesized & verified product repository ({repo_name})",
        }
        for endpoint in (f"/orgs/{self.github_org}/repos", "/user/repos"):
            try:
                self._github_api("POST", endpoint, bearer_token=token, body=payload)
                time.sleep(1.0)
                return
            except GitHubApiError as exc:
                if exc.code == 422:  # Repository already exists
                    return
                if exc.code == 404 and endpoint.startswith("/orgs/"):
                    continue
                raise

    def _push_via_github_git_data_api(
        self, repo_path: Path, repo_name: str, token: str, commit_message: str
    ) -> str:
        """Commits all files in repo_path to GitHub via REST API (handles empty repos and missing git CLI)."""
        self._ensure_remote_github_repo(repo_name, token, auto_init=False)
        repo_prefix = f"/repos/{self.github_org}/{repo_name}"

        files_to_upload: List[tuple[str, bytes]] = []
        for fpath in sorted(repo_path.rglob("*")):
            if not fpath.is_file():
                continue
            rel = str(fpath.relative_to(repo_path)).replace("\\", "/")
            if rel.startswith(".git/") or rel.startswith(".vcs_fallback/"):
                continue
            files_to_upload.append((rel, fpath.read_bytes()))

        if not files_to_upload:
            raise RuntimeError(f"No files found in {repo_path} to commit to GitHub.")

        # Check whether main branch already has commits or if the repo is completely empty (409/404)
        parent_sha: Optional[str] = None
        base_tree_sha: Optional[str] = None
        try:
            ref_data = self._github_api("GET", f"{repo_prefix}/git/ref/heads/main", bearer_token=token)
            parent_sha = str(ref_data["object"]["sha"])
            parent_commit = self._github_api("GET", f"{repo_prefix}/git/commits/{parent_sha}", bearer_token=token)
            base_tree_sha = str(parent_commit["tree"]["sha"])
        except GitHubApiError as exc:
            if exc.code not in (404, 409):
                raise

        # If repository is empty, bootstrap `main` via Contents API with the first file
        if parent_sha is None:
            first_path, first_bytes = files_to_upload[0]
            put_resp = self._github_api(
                "PUT",
                f"{repo_prefix}/contents/{first_path}",
                bearer_token=token,
                body={
                    "message": f"chore(init): bootstrap {first_path}",
                    "content": base64.b64encode(first_bytes).decode("ascii"),
                    "branch": "main",
                    "committer": {"name": self._bot_name, "email": self._bot_email},
                },
            )
            parent_sha = str(put_resp["commit"]["sha"])
            base_tree_sha = str(put_resp["commit"]["tree"]["sha"])
            remaining_files = files_to_upload[1:]
        else:
            remaining_files = files_to_upload

        if not remaining_files:
            return parent_sha

        tree_items: List[Dict[str, str]] = []
        for rel, content_bytes in remaining_files:
            blob = self._github_api(
                "POST",
                f"{repo_prefix}/git/blobs",
                bearer_token=token,
                body={"content": base64.b64encode(content_bytes).decode("ascii"), "encoding": "base64"},
            )
            tree_items.append(
                {
                    "path": rel,
                    "mode": "100644",
                    "type": "blob",
                    "sha": str(blob["sha"]),
                }
            )

        new_tree = self._github_api(
            "POST",
            f"{repo_prefix}/git/trees",
            bearer_token=token,
            body={"base_tree": base_tree_sha, "tree": tree_items},
        )
        new_commit = self._github_api(
            "POST",
            f"{repo_prefix}/git/commits",
            bearer_token=token,
            body={
                "message": commit_message,
                "tree": str(new_tree["sha"]),
                "parents": [parent_sha],
                "author": {"name": self._bot_name, "email": self._bot_email},
            },
        )
        new_sha = str(new_commit["sha"])
        self._github_api(
            "PATCH",
            f"{repo_prefix}/git/refs/heads/main",
            bearer_token=token,
            body={"sha": new_sha, "force": True},
        )
        return new_sha

    def _push_to_github(self, repo_path: Path, repo_name: str, token: str, commit_message: str) -> Optional[str]:
        self._ensure_remote_github_repo(repo_name, token, auto_init=False)

        if self._git_bin:
            auth_remote = f"https://x-access-token:{token}@github.com/{self.github_org}/{repo_name}.git"
            remotes = self._git(repo_path, "remote").split()
            if "origin" in remotes:
                self._git(repo_path, "remote", "set-url", "origin", auth_remote)
            else:
                self._git(repo_path, "remote", "add", "origin", auth_remote)
            try:
                self._git(
                    repo_path,
                    "-c",
                    "credential.helper=",
                    "-c",
                    "url.https://github.com/.insteadOf=git@github.com:",
                    "push",
                    "-u",
                    "origin",
                    "main",
                )
                return None
            except Exception:
                # Fall back to GitHub REST Git Data API if local git push fails
                pass

        return self._push_via_github_git_data_api(repo_path, repo_name, token, commit_message)

    def publish_existing_repo(self, product_id: str) -> str:
        """Publishes an already-generated local product directory to GitHub and returns the commit SHA."""
        path = self.repo_dir(product_id)
        if not path.exists():
            raise FileNotFoundError(f"Local repository directory not found: {path}")
        if not self._is_github_enabled():
            raise RuntimeError("GitHub publishing is not configured (set GITHUB_ORG and GitHub App credentials in .env).")

        token = self._get_installation_token()
        repo_name = self._safe_repo_name(product_id)
        msg = f"feat(#1): publish {product_id} to GitHub"

        if self._git_bin:
            if not (path / ".git").exists():
                self._git(path, "init", "-b", "main")
            self._git(path, "config", "user.name", self._bot_name)
            self._git(path, "config", "user.email", self._bot_email)
            self._git(path, "add", "-A")
            self._git(path, "commit", "--allow-empty", "-m", msg)
            sha = self._git(path, "rev-parse", "HEAD").strip()
            remote_sha = self._push_to_github(path, repo_name, token, msg)
            return remote_sha or sha

        remote_sha = self._push_to_github(path, repo_name, token, msg)
        return remote_sha or self._record_fallback_commit(path, msg)

    def ensure_repo(self, product_id: str) -> Path:
        path = self.repo_dir(product_id)
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
            if self._is_github_enabled() and self._has_github_app_credentials():
                try:
                    self._resolve_bot_identity(self._build_app_jwt())
                except Exception:
                    pass

            issues_file = path / "ISSUES.json"
            issues_file.write_text(json.dumps({"issues": []}, indent=2), encoding="utf-8")
            if self._git_bin:
                self._git(path, "init", "-b", "main")
                self._git(path, "config", "user.name", self._bot_name)
                self._git(path, "config", "user.email", self._bot_email)
                self._git(path, "add", "ISSUES.json")
                self._git(path, "commit", "-m", f"chore(init): initialize repository for {product_id}")
            else:
                self._record_fallback_commit(path, f"chore(init): initialize repository for {product_id}")
        return path

    def create_issue(
        self,
        product_id: str,
        *,
        title: str,
        body: str,
        labels: Optional[List[str]] = None,
    ) -> int:
        path = self.ensure_repo(product_id)
        issues_file = path / "ISSUES.json"
        data = json.loads(issues_file.read_text(encoding="utf-8"))
        issues: List[Dict[str, Any]] = data.get("issues", [])
        issue_id = len(issues) + 1
        gh_issue_number: Optional[int] = None

        if self._is_github_enabled():
            try:
                token = self._get_installation_token()
                repo_name = self._safe_repo_name(product_id)
                self._ensure_remote_github_repo(repo_name, token, auto_init=False)
                gh_resp = self._github_api(
                    "POST",
                    f"/repos/{self.github_org}/{repo_name}/issues",
                    bearer_token=token,
                    body={"title": title, "body": body, "labels": labels or []},
                )
                if gh_resp.get("number"):
                    gh_issue_number = int(gh_resp["number"])
                    issue_id = gh_issue_number
            except Exception:
                pass

        issues.append(
            {
                "id": issue_id,
                "github_issue_number": gh_issue_number,
                "title": title,
                "body": body,
                "status": "open",
                "labels": labels or [],
            }
        )
        issues_file.write_text(json.dumps({"issues": issues}, indent=2), encoding="utf-8")
        return issue_id

    def close_issue(self, product_id: str, issue_id: int, commit_sha: str) -> None:
        path = self.ensure_repo(product_id)
        issues_file = path / "ISSUES.json"
        data = json.loads(issues_file.read_text(encoding="utf-8"))
        gh_num: Optional[int] = None
        for iss in data.get("issues", []):
            if iss["id"] == issue_id:
                iss["status"] = "closed"
                iss["closed_by_commit"] = commit_sha
                gh_num = iss.get("github_issue_number")
        issues_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

        if self._is_github_enabled() and gh_num:
            try:
                token = self._get_installation_token()
                repo_name = self._safe_repo_name(product_id)
                self._github_api(
                    "PATCH",
                    f"/repos/{self.github_org}/{repo_name}/issues/{gh_num}",
                    bearer_token=token,
                    body={"state": "closed"},
                )
            except Exception:
                pass

    def write_and_commit(
        self,
        product_id: str,
        *,
        files_map: Dict[str, str],
        issue_id: int,
        run_id: str,
        order_id: str,
        summary: str,
    ) -> str:
        path = self.ensure_repo(product_id)
        for rel_path, content in files_map.items():
            target = path / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        msg = f"feat(#{issue_id}): {summary}\n\nRefs: #{issue_id}\nRun: {run_id}\nOrder: {order_id}"
        if self._git_bin:
            self._git(path, "add", "-A")
            self._git(path, "commit", "--allow-empty", "-m", msg)
            sha = self._git(path, "rev-parse", "HEAD").strip()
        else:
            sha = self._record_fallback_commit(path, msg)

        if self._is_github_enabled():
            token = self._get_installation_token()
            remote_sha = self._push_to_github(path, self._safe_repo_name(product_id), token, msg)
            if remote_sha:
                sha = remote_sha

        self.close_issue(product_id, issue_id, sha)
        return sha

    def _git(self, cwd: Path, *args: str) -> str:
        assert self._git_bin is not None
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        proc = subprocess.run(
            [self._git_bin, *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        return proc.stdout

    @staticmethod
    def _record_fallback_commit(repo_path: Path, message: str) -> str:
        meta_dir = repo_path / ".vcs_fallback"
        meta_dir.mkdir(parents=True, exist_ok=True)
        log_file = meta_dir / "commits.json"
        commits = json.loads(log_file.read_text(encoding="utf-8")) if log_file.exists() else []
        hasher = hashlib.sha1()
        hasher.update(message.encode("utf-8"))
        hasher.update(str(time.time()).encode("utf-8"))
        for f in sorted(repo_path.rglob("*")):
            if f.is_file() and ".vcs_fallback" not in f.parts:
                hasher.update(str(f.relative_to(repo_path)).encode("utf-8"))
                hasher.update(f.read_bytes())
        sha = hasher.hexdigest()
        commits.append({"sha": sha, "message": message, "ts": time.time()})
        log_file.write_text(json.dumps(commits, indent=2), encoding="utf-8")
        return sha