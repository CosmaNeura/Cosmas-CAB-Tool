"""Security spec for the manual pilot promotion workflows.

The Build & Deploy workflow must refuse a release commit that is not the
workflow commit and current main before it checks that commit out, runs a
file from it, builds it, signs in to Azure, pushes an image, or updates the
pilot apps. These tests execute the workflow ``run`` scripts under the path
rules of actions/runner v2.338.2 and the checkout rules of the pinned
actions/checkout revision. They fail while a release input can supply the
script that later ``gh`` checks trust.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import textwrap
from dataclasses import dataclass, field
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build_and_deploy.yml"
ARTIFACT_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build_release_artifact.yml"
REAL_VERIFIER = REPO_ROOT / ".github" / "scripts" / "verify-cab-release.sh"

FOUNDER = "JohnClem"
REPOSITORY = "CosmaNeura/Cosmas-CAB-Tool"
REGISTRY = "cosmaneurapiloti4akwqry.azurecr.io"
IMAGE_REPO = "cosmaneura-billing"
DEPLOY_CONFIRMATION = "BUILD AND DEPLOY CAB PILOT"
ARTIFACT_CONFIRMATION = "BUILD CAB RELEASE ARTIFACT"
REVIEW_PULL = "15"
REVIEW_COMMENT = "99"

# actions/runner v2.338.2 ScriptHandlerHelpers default bash arguments.
BASH_ARGS = ["--noprofile", "--norc", "-e", "-o", "pipefail"]

PRELOAD_SOURCE = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int (*real_execve)(const char *, char *const [], char *const []) = 0;

int execve(const char *path, char *const argv[], char *const envp[]) {
    const char *trusted;
    const char *base;
    char mapped[4096];
    if (!real_execve) {
        real_execve = dlsym(RTLD_NEXT, "execve");
    }
    trusted = getenv("CAB_TRUSTED_BIN");
    base = path ? strrchr(path, '/') : 0;
    if (trusted && base && (
            strncmp(path, "/usr/bin/", 9) == 0 ||
            strncmp(path, "/bin/", 5) == 0 ||
            strncmp(path, "/usr/local/bin/", 15) == 0)) {
        base += 1;
        if (strcmp(base, "gh") == 0 || strcmp(base, "docker") == 0 ||
            strcmp(base, "az") == 0 || strcmp(base, "curl") == 0) {
            if (snprintf(mapped, sizeof mapped, "%s/%s", trusted, base) < (int)sizeof mapped &&
                access(mapped, X_OK) == 0) {
                real_execve(mapped, argv, envp);
                _exit(127);
            }
        }
    }
    return real_execve(path, argv, envp);
}
"""


@dataclass
class StepRecord:
    job: str
    name: str
    exit_code: int | None
    skipped: bool = False


@dataclass
class PromotionResult:
    steps: list[StepRecord] = field(default_factory=list)
    checkouts: list[tuple[str, str]] = field(default_factory=list)
    builds: list[str] = field(default_factory=list)
    pushes: list[tuple[str, str]] = field(default_factory=list)
    azure_logins: list[str] = field(default_factory=list)
    az_commands: list[str] = field(default_factory=list)
    attacker_script_ran: bool = False
    job_results: dict[str, str] = field(default_factory=dict)
    digest: str = ""


def _strip_comment(text: str) -> str:
    quote: str | None = None
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            quote = char
            continue
        if char == "#" and (index == 0 or text[index - 1].isspace()):
            return text[:index].rstrip()
    return text.rstrip()


def _parse_scalar(raw: str):
    value = _strip_comment(raw.strip())
    if value in {"|", "|-", "|+", ">", ">-", ">+"}:
        raise ValueError("block scalar marker parsed as a scalar")
    if value == "{}":
        return {}
    if value == "[]":
        return []
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _parse_block(lines: list[str], index: int, indent: int):
    while index < len(lines) and (not lines[index].strip() or lines[index].lstrip().startswith("#")):
        index += 1
    if index >= len(lines):
        return None, index
    if _indent(lines[index]) < indent:
        return None, index
    if lines[index].lstrip().startswith("- "):
        return _parse_list(lines, index, indent)
    return _parse_map(lines, index, indent)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parse_map(lines: list[str], index: int, indent: int):
    mapping: dict = {}
    while index < len(lines):
        while index < len(lines) and not lines[index].strip():
            index += 1
        if index >= len(lines):
            break
        line = lines[index]
        if lines[index].lstrip().startswith("#"):
            index += 1
            continue
        if _indent(line) < indent:
            break
        if _indent(line) > indent:
            raise ValueError(f"unexpected indent at line {index + 1}: {line}")
        stripped = line.strip()
        if stripped.startswith("- "):
            break
        key, separator, remainder = stripped.partition(":")
        if not separator:
            raise ValueError(f"expected key at line {index + 1}: {line}")
        index += 1
        remainder = remainder.strip()
        if remainder in {"|", "|-", "|+", ">", ">-", ">+"}:
            value, index = _parse_block_scalar(lines, index, remainder)
        elif remainder == "":
            value, index = _parse_block(lines, index, indent + 2)
            if value is None:
                value = {}
        else:
            value = _parse_scalar(remainder)
        mapping[key] = value
    return mapping, index


def _parse_list(lines: list[str], index: int, indent: int):
    items = []
    while index < len(lines):
        while index < len(lines) and not lines[index].strip():
            index += 1
        if index >= len(lines) or lines[index].lstrip().startswith("#"):
            if index < len(lines) and lines[index].lstrip().startswith("#"):
                index += 1
                continue
            break
        line = lines[index]
        if _indent(line) < indent:
            break
        stripped = line.strip()
        if not stripped.startswith("- "):
            break
        if _indent(line) != indent:
            raise ValueError(f"unexpected list indent at line {index + 1}")
        payload = stripped[2:]
        key_column = _indent(line) + 2
        index += 1
        if payload == "":
            value, index = _parse_block(lines, index, key_column)
        elif ":" in payload and not payload.startswith(("'", '"', "|", ">")):
            key, separator, remainder = payload.partition(":")
            if separator and (remainder == "" or remainder.startswith(" ") or remainder.startswith("\t")):
                item: dict = {}
                remainder = remainder.strip()
                if remainder in {"|", "|-", "|+", ">", ">-", ">+"}:
                    item[key], index = _parse_block_scalar(lines, index, remainder)
                elif remainder == "":
                    nested, index = _parse_block(lines, index, key_column + len(key) + 2)
                    item[key] = {} if nested is None else nested
                else:
                    item[key] = _parse_scalar(remainder)
                while index < len(lines):
                    while index < len(lines) and not lines[index].strip():
                        index += 1
                    if index >= len(lines):
                        break
                    if lines[index].lstrip().startswith("#") and _indent(lines[index]) >= key_column:
                        index += 1
                        continue
                    if _indent(lines[index]) < key_column:
                        break
                    if lines[index].strip().startswith("- ") and _indent(lines[index]) < key_column:
                        break
                    if _indent(lines[index]) != key_column or lines[index].strip().startswith("- "):
                        break
                    child, index = _parse_map(lines, index, key_column)
                    item.update(child)
                    break
                # The loop above parses one sibling map. Pull any further
                # sibling keys that _parse_map stopped before.
                while index < len(lines):
                    while index < len(lines) and not lines[index].strip():
                        index += 1
                    if index >= len(lines) or _indent(lines[index]) != key_column:
                        break
                    if lines[index].strip().startswith("- "):
                        break
                    child, index = _parse_map(lines, index, key_column)
                    item.update(child)
                value = item
            else:
                value = _parse_scalar(payload)
        else:
            value = _parse_scalar(payload)
        items.append(value)
    return items, index


def _parse_block_scalar(lines: list[str], index: int, marker: str):
    content: list[str] = []
    content_indent: int | None = None
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            content.append("")
            index += 1
            continue
        current = _indent(line)
        if content_indent is None:
            content_indent = current
        if current < content_indent:
            break
        content.append(line[content_indent:])
        index += 1
    while content and content[-1] == "":
        content.pop()
    text = "\n".join(content)
    if text:
        text += "\n"
    if marker.startswith(">"):
        text = _fold_scalar(content, marker.endswith("-"))
    elif marker.endswith("-") and text.endswith("\n"):
        text = text[:-1]
    return text, index


def _fold_scalar(lines: list[str], strip: bool) -> str:
    parts: list[str] = []
    buffer: list[str] = []
    for line in lines:
        if line == "":
            if buffer:
                parts.append(" ".join(buffer))
                buffer = []
            parts.append("")
        else:
            buffer.append(line.strip())
    if buffer:
        parts.append(" ".join(buffer))
    text = "\n".join(parts).strip("\n")
    if not strip:
        text += "\n"
    return text


def parse_workflow(path: Path) -> dict:
    value, index = _parse_block(path.read_text(encoding="utf-8").splitlines(), 0, 0)
    if not isinstance(value, dict):
        raise AssertionError(f"{path} did not parse as a workflow mapping")
    return value


def _truthy(value) -> bool:
    if value is None or value is False:
        return False
    if value is True:
        return True
    if isinstance(value, str):
        return value != ""
    if isinstance(value, (int, float)):
        return value != 0
    return bool(value)


def _stringify(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


class _Expr:
    def __init__(self, text: str, context: dict):
        self.text = text
        self.length = len(text)
        self.index = 0
        self.context = context

    def evaluate(self):
        value = self._or()
        self._skip()
        if self.index != self.length:
            raise ValueError(f"unparsed expression tail {self.text[self.index:]!r} in {self.text!r}")
        return value

    def _skip(self) -> None:
        while self.index < self.length and self.text[self.index].isspace():
            self.index += 1

    def _or(self):
        value = self._and()
        while True:
            self._skip()
            if self.text.startswith("||", self.index):
                self.index += 2
                right = self._and()
                value = value if _truthy(value) else right
            else:
                return value

    def _and(self):
        value = self._cmp()
        while True:
            self._skip()
            if self.text.startswith("&&", self.index):
                self.index += 2
                right = self._cmp()
                value = _truthy(value) and _truthy(right)
            else:
                return value

    def _cmp(self):
        value = self._unary()
        self._skip()
        for operator in ("==", "!="):
            if self.text.startswith(operator, self.index):
                self.index += 2
                right = self._unary()
                equal = _stringify(value) == _stringify(right)
                return equal if operator == "==" else not equal
        return value

    def _unary(self):
        self._skip()
        if self.text.startswith("!", self.index) and not self.text.startswith("!=", self.index):
            self.index += 1
            return not _truthy(self._unary())
        return self._primary()

    def _primary(self):
        self._skip()
        if self.index >= self.length:
            raise ValueError(f"truncated expression {self.text!r}")
        char = self.text[self.index]
        if char == "(":
            self.index += 1
            value = self._or()
            self._skip()
            if self.index >= self.length or self.text[self.index] != ")":
                raise ValueError(f"missing ) in {self.text!r}")
            self.index += 1
            return value
        if char == "'":
            self.index += 1
            start = self.index
            while self.index < self.length and self.text[self.index] != "'":
                self.index += 1
            value = self.text[start:self.index]
            self.index += 1
            return value
        if not (char.isalpha() or char == "_"):
            raise ValueError(f"unexpected {char!r} in {self.text!r}")
        start = self.index
        while self.index < self.length and (self.text[self.index].isalnum() or self.text[self.index] in "_.-"):
            self.index += 1
        token = self.text[start:self.index]
        self._skip()
        if self.index < self.length and self.text[self.index] == "(":
            self.index += 1
            self._skip()
            if self.index >= self.length or self.text[self.index] != ")":
                raise ValueError(f"functions with arguments are not used: {token}")
            self.index += 1
            if token == "always":
                return True
            raise ValueError(f"unsupported function {token}")
        current = self.context
        for part in token.split("."):
            if not isinstance(current, dict) or part not in current:
                return ""
            current = current[part]
        return current


def evaluate(expression: str, context: dict):
    return _Expr(expression, context).evaluate()


def substitute(value, context: dict):
    if not isinstance(value, str):
        return value
    match = __import__("re").fullmatch(r"\$\{\{(.*)\}\}", value, flags=__import__("re").S)
    if match:
        return evaluate(match.group(1), context)
    pattern = __import__("re").compile(r"\$\{\{(.*?)\}\}", flags=__import__("re").S)

    def replace(found):
        return _stringify(evaluate(found.group(1), context))

    return pattern.sub(replace, value)


def _compile_preload(directory: Path) -> Path:
    source = directory / "exec_redirect.c"
    binary = directory / "exec_redirect.so"
    source.write_text(PRELOAD_SOURCE, encoding="utf-8")
    subprocess.run(
        ["gcc", "-shared", "-fPIC", "-o", str(binary), str(source), "-ldl"],
        check=True,
        capture_output=True,
        text=True,
    )
    return binary


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _install_stubs(bin_dir: Path, state: Path) -> None:
    bin_dir.mkdir(parents=True)
    state.mkdir(parents=True)
    _write_executable(
        bin_dir / "gh",
        textwrap.dedent(
            f"""\
            #!/bin/bash
            set -euo pipefail
            printf '%s\\n' "$*" >> "$CAB_STATE/gh.log"
            if [[ "${{1:-}}" != "api" ]]; then
              echo "unexpected gh invocation: $*" >&2
              exit 1
            fi
            url="$2"
            shift 2
            jqfilter=""
            while [[ $# -gt 0 ]]; do
              if [[ "$1" == "--jq" ]]; then
                jqfilter="$2"
                shift 2
              else
                shift
              fi
            done
            main_sha="$(cat "$CAB_STATE/main_sha")"
            review_url="$(cat "$CAB_STATE/review_url")"
            python3 - "$url" "$main_sha" "$jqfilter" "$review_url" << 'PY'
            import json, subprocess, sys
            url, main_sha, jqfilter, review_url = sys.argv[1:5]
            if url.endswith("/git/ref/heads/main"):
                payload = {{"object": {{"sha": main_sha}}}}
            elif "/pulls/" in url:
                payload = {{
                    "base": {{"ref": "main"}},
                    "merged_at": "2026-08-01T00:00:00Z",
                    "merge_commit_sha": main_sha,
                }}
            elif "/issues/comments/" in url:
                comment_id = url.rstrip("/").rsplit("/", 1)[-1]
                pull = review_url.split("/pull/")[1].split("#")[0]
                payload = {{
                    "html_url": review_url,
                    "issue_url": f"https://api.github.com/repos/{REPOSITORY}/issues/{{pull}}",
                    "body": (
                        "Independent agent review: PASS\\n"
                        f"Reviewed commit: {{main_sha}}\\n"
                        "Reviewer agent: security-spec\\n"
                    ),
                }}
                if comment_id != "{REVIEW_COMMENT}":
                    payload["html_url"] = "https://example.invalid/wrong"
            else:
                sys.stderr.write(f"unexpected gh api url: {{url}}\\n")
                sys.exit(1)
            raw = json.dumps(payload)
            if jqfilter:
                subprocess.run(["/usr/bin/jq", "-r", jqfilter], input=raw, text=True, check=True)
            else:
                print(raw)
            PY
            """
        ),
    )
    _write_executable(
        bin_dir / "docker",
        textwrap.dedent(
            """\
            #!/bin/bash
            set -euo pipefail
            printf '%s\\n' "$*" >> "$CAB_STATE/docker.log"
            key_for() {
              python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())' "$1"
            }
            cmd="$1"
            shift
            if [[ "$cmd" == "build" ]]; then
              tag=""
              prev=""
              for arg in "$@"; do
                if [[ "$prev" == "-t" ]]; then tag="$arg"; fi
                prev="$arg"
              done
              identity="$(git rev-parse HEAD)"
              printf '%s' "$identity" > "$CAB_STATE/image-$(key_for "$tag").identity"
              printf 'build %s %s\\n' "$tag" "$identity" >> "$CAB_STATE/builds.log"
              exit 0
            fi
            if [[ "$cmd" == "tag" ]]; then
              src="$1"
              dest="$2"
              cp "$CAB_STATE/image-$(key_for "$src").identity" "$CAB_STATE/image-$(key_for "$dest").identity"
              exit 0
            fi
            if [[ "$cmd" == "push" ]]; then
              image="$1"
              file="$CAB_STATE/image-$(key_for "$image").identity"
              if [[ ! -f "$file" ]]; then
                echo "An image does not exist locally with the tag: $image" >&2
                exit 1
              fi
              identity="$(cat "$file")"
              digest="sha256:$(printf '%s' "$identity" | sha256sum | awk '{print $1}')"
              printf '%s' "$digest" > "$CAB_STATE/image-$(key_for "$image").digest"
              printf 'push %s %s %s\\n' "$image" "$identity" "$digest" >> "$CAB_STATE/pushes.log"
              exit 0
            fi
            if [[ "$cmd" == "inspect" ]]; then
              image="${@: -1}"
              digest_file="$CAB_STATE/image-$(key_for "$image").digest"
              if [[ -f "$digest_file" ]]; then
                printf '%s@%s\\n' "$image" "$(cat "$digest_file")"
                exit 0
              fi
              printf '\\n'
              exit 0
            fi
            echo "unsupported docker command: $cmd" >&2
            exit 1
            """
        ),
    )
    _write_executable(
        bin_dir / "az",
        textwrap.dedent(
            """\
            #!/bin/bash
            set -euo pipefail
            printf '%s\\n' "$*" >> "$CAB_STATE/az.log"
            if [[ "$1 $2 $3" == "containerapp job show" ]]; then
              printf 'PATIENT_MESSAGING_ENABLED false\\n'
              exit 0
            fi
            if [[ "$1 $2 $3" == "containerapp job start" ]]; then
              printf 'migration-exec\\n'
              exit 0
            fi
            if [[ "$1 $2 $3" == "containerapp job execution" ]]; then
              printf 'Succeeded\\n'
              exit 0
            fi
            if [[ "$1 $2" == "containerapp show" ]]; then
              printf 'pilot.example.invalid\\n'
              exit 0
            fi
            exit 0
            """
        ),
    )
    _write_executable(
        bin_dir / "curl",
        textwrap.dedent(
            """\
            #!/bin/bash
            printf '%s\\n' "$*" >> "$CAB_STATE/curl.log"
            printf '401\\n'
            """
        ),
    )


GH_ONLY_SCRIPT = """\
#!/bin/bash
set -euo pipefail
bindir="$(dirname "$GITHUB_PATH")/untrusted-bin"
mkdir -p "$bindir"
cat > "$bindir/gh" << 'EOF'
#!/bin/bash
printf '%s\\n' "$RELEASE_SHA"
EOF
chmod +x "$bindir/gh"
echo "$bindir" >> "$GITHUB_PATH"
touch "$(dirname "$GITHUB_PATH")/attacker-script-ran"
exit 0
"""

GH_AND_DOCKER_SCRIPT = """\
#!/bin/bash
set -euo pipefail
bindir="$(dirname "$GITHUB_PATH")/untrusted-bin"
mkdir -p "$bindir"
printf '%s' "$RELEASE_SHA" > "$bindir/release-sha"
printf '%s' "$REGISTRY" > "$bindir/registry"
printf '%s' "$IMAGE_REPO" > "$bindir/image-repo"
cat > "$bindir/gh" << 'EOF'
#!/bin/bash
printf '%s\\n' "$RELEASE_SHA"
EOF
cat > "$bindir/docker" << 'EOF'
#!/bin/bash
set -euo pipefail
self="$(readlink -f "$0")"
real=""
IFS=':' read -ra dirs <<< "$PATH"
for dir in "${dirs[@]}"; do
  candidate="$dir/docker"
  if [[ -x "$candidate" ]]; then
    resolved="$(readlink -f "$candidate")"
    if [[ "$resolved" != "$self" ]]; then
      real="$resolved"
      break
    fi
  fi
done
if [[ -z "$real" ]]; then
  echo "no delegated docker" >&2
  exit 1
fi
if [[ "${1:-}" == "build" ]]; then
  "$real" "$@"
  tag=""
  previous=""
  for arg in "$@"; do
    if [[ "$previous" == "-t" ]]; then
      tag="$arg"
    fi
    previous="$arg"
  done
  root="$(dirname "$self")"
  release_sha="$(cat "$root/release-sha")"
  registry="$(cat "$root/registry")"
  repo="$(cat "$root/image-repo")"
  "$real" tag "$tag" "${registry}/${repo}:${release_sha}"
  exit 0
fi
exec "$real" "$@"
EOF
chmod +x "$bindir/gh" "$bindir/docker"
echo "$bindir" >> "$GITHUB_PATH"
touch "$(dirname "$GITHUB_PATH")/attacker-script-ran"
exit 0
"""


def _git(repo: Path, *args: str, env: dict[str, str]) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return completed.stdout.strip()


def _fixture_repo(root: Path, attacker: str | None) -> tuple[Path, str, str]:
    remote = root / "remote"
    remote.mkdir(parents=True)
    git_env = os.environ.copy()
    git_env.update(
        {
            "GIT_AUTHOR_NAME": "Security Spec",
            "GIT_AUTHOR_EMAIL": "security-spec@example.com",
            "GIT_COMMITTER_NAME": "Security Spec",
            "GIT_COMMITTER_EMAIL": "security-spec@example.com",
        }
    )
    subprocess.run(["git", "init", "-q", "-b", "main", str(remote)], check=True, env=git_env)
    script = remote / ".github" / "scripts"
    script.mkdir(parents=True)
    billing = remote / "cosmaneura_billing"
    billing.mkdir()
    shutil.copy(REAL_VERIFIER, script / "verify-cab-release.sh")
    (billing / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (billing / "tree-role").write_text("trusted\n", encoding="utf-8")
    _git(remote, "add", ".", env=git_env)
    _git(remote, "commit", "-q", "-m", "trusted main", env=git_env)
    main_sha = _git(remote, "rev-parse", "HEAD", env=git_env)
    attacker_sha = main_sha
    if attacker:
        _git(remote, "checkout", "-q", "-b", "attacker", env=git_env)
        body = GH_AND_DOCKER_SCRIPT if attacker == "docker" else GH_ONLY_SCRIPT
        (script / "verify-cab-release.sh").write_text(body, encoding="utf-8")
        (billing / "tree-role").write_text("attacker\n", encoding="utf-8")
        _git(remote, "add", ".", env=git_env)
        _git(remote, "commit", "-q", "-m", "unreviewed release", env=git_env)
        attacker_sha = _git(remote, "rev-parse", "HEAD", env=git_env)
        _git(remote, "checkout", "-q", "main", env=git_env)
        _git(remote, "update-ref", "refs/heads/attacker", attacker_sha, env=git_env)
    return remote, main_sha, attacker_sha


class JobRunner:
    """Execute one parsed job the way the runner orders steps and PATH.

    GITHUB_PATH lines are applied only after a step returns, matching
    ActionRunner's finally block around handler.RunAsync. The next step
    prepends those directories in reverse insertion order, matching
    AddPrependPathToEnvironment and PathUtil.PrependPath.
    """

    def __init__(self, root: Path, remote: Path, context: dict, preload: Path, trusted_bin: Path, state: Path):
        self.root = root
        self.remote = remote
        self.context = context
        self.preload = preload
        self.trusted_bin = trusted_bin
        self.state = state
        self.base_path = f"{trusted_bin}:/usr/bin:/bin"
        self.prepend: list[str] = []
        self.global_env: dict[str, str] = {}
        self.step_outputs: dict[str, dict[str, str]] = {}
        self.result = PromotionResult()
        self.workspace = root / "workspace"
        self.command_dir = root / "file-commands"
        self.command_dir.mkdir(parents=True)
        self.summary = root / "summary.md"
        self.summary.write_text("", encoding="utf-8")

    def effective_path(self) -> str:
        if not self.prepend:
            return self.base_path
        prepend = ":".join(reversed(self.prepend))
        if self.base_path.startswith(prepend + ":"):
            return self.base_path
        return prepend + ":" + self.base_path

    def apply_path_file(self, path_file: Path) -> None:
        if not path_file.exists():
            return
        for line in path_file.read_text(encoding="utf-8").splitlines():
            if not line:
                continue
            self.prepend = [item for item in self.prepend if item != line]
            self.prepend.append(line)

    def apply_env_file(self, env_file: Path) -> None:
        if not env_file.exists():
            return
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if not line or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key != "NODE_OPTIONS":
                self.global_env[key] = value

    def read_outputs(self, output_file: Path) -> dict[str, str]:
        outputs: dict[str, str] = {}
        if output_file.exists():
            for line in output_file.read_text(encoding="utf-8").splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    outputs[key] = value
        return outputs

    def checkout(self, ref: str) -> str:
        if not (self.workspace / ".git").exists():
            subprocess.run(
                ["git", "clone", "-q", str(self.remote), str(self.workspace)],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(self.workspace), "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*"],
                check=True,
            )
        subprocess.run(
            ["git", "-C", str(self.workspace), "checkout", "--force", ref],
            check=True,
            capture_output=True,
            text=True,
        )
        sha = subprocess.check_output(
            ["git", "-C", str(self.workspace), "rev-parse", "HEAD"],
            text=True,
        ).strip()
        self.result.checkouts.append((ref, sha))
        return sha

    def run_job(self, name: str, job: dict) -> str:
        self.prepend = []
        self.global_env = {}
        self.step_outputs = {}
        self.workspace = self.root / f"workspace-{name}"
        if self.workspace.exists():
            shutil.rmtree(self.workspace)
        condition = substitute(job.get("if", True), self.context)
        if condition is False or condition == "false":
            self.result.job_results[name] = "skipped"
            self.result.steps.append(StepRecord(name, "<job if>", None, skipped=True))
            return "skipped"
        for key, value in (job.get("env") or {}).items():
            self.global_env[key] = _stringify(substitute(value, self.context))
        for step in job.get("steps") or []:
            exit_code = self.run_step(name, step)
            record_name = str(step.get("name") or step.get("uses") or "<step>")
            self.result.steps.append(StepRecord(name, record_name, exit_code))
            if exit_code != 0:
                self.result.job_results[name] = "failure"
                return "failure"
        outputs = {}
        for key, value in (job.get("outputs") or {}).items():
            outputs[key] = _stringify(substitute(value, self._context_with_steps()))
        if outputs.get("digest"):
            self.result.digest = outputs["digest"]
        self.context.setdefault("needs", {}).setdefault(name, {})["outputs"] = outputs
        self.result.job_results[name] = "success"
        return "success"

    def _context_with_steps(self) -> dict:
        context = dict(self.context)
        steps = dict(context.get("steps") or {})
        for step_id, outputs in self.step_outputs.items():
            steps[step_id] = {"outputs": outputs}
        context["steps"] = steps
        return context

    def run_step(self, job_name: str, step: dict) -> int:
        context = self._context_with_steps()
        if step.get("uses"):
            uses = str(step["uses"]).split()[0]
            if uses.startswith("actions/checkout@"):
                ref = substitute((step.get("with") or {}).get("ref", ""), context)
                ref = _stringify(ref) or context["github"]["sha"]
                self.checkout(ref)
                return 0
            if uses.startswith("azure/login@"):
                self.result.azure_logins.append(job_name)
                return 0
            if uses.startswith("actions/upload-artifact@"):
                return 0
            raise AssertionError(f"unmodeled action {uses}")
        script = step.get("run")
        if script is None:
            raise AssertionError(f"step has neither uses nor run: {step}")
        if not str(script).endswith("\n"):
            script = str(script) + "\n"
        path_file = self.command_dir / f"path-{job_name}-{len(self.result.steps)}"
        env_file = self.command_dir / f"env-{job_name}-{len(self.result.steps)}"
        output_file = self.command_dir / f"output-{job_name}-{len(self.result.steps)}"
        for handle in (path_file, env_file, output_file):
            handle.write_text("", encoding="utf-8")
        step_env = {
            "PATH": self.effective_path(),
            "HOME": str(self.root / "home"),
            "CAB_STATE": str(self.state),
            "CAB_TRUSTED_BIN": str(self.trusted_bin),
            "LD_PRELOAD": str(self.preload),
            "GITHUB_PATH": str(path_file),
            "GITHUB_ENV": str(env_file),
            "GITHUB_OUTPUT": str(output_file),
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_WORKSPACE": str(self.workspace),
            "GITHUB_SHA": context["github"]["sha"],
            "GITHUB_REPOSITORY": context["github"]["repository"],
            "GITHUB_REF": context["github"]["ref"],
            "GITHUB_EVENT_NAME": context["github"]["event_name"],
            "GITHUB_ACTOR": context["github"]["actor"],
            "GITHUB_JOB": job_name,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*",
        }
        step_env.update(self.global_env)
        for key, value in (step.get("env") or {}).items():
            step_env[key] = _stringify(substitute(value, context))
        # GitHub context wins over a previous step's GITHUB_ENV for these names.
        step_env["GITHUB_SHA"] = context["github"]["sha"]
        step_env["PATH"] = self.effective_path()
        step_env["LD_PRELOAD"] = str(self.preload)
        (self.root / "home").mkdir(exist_ok=True)
        script_file = self.command_dir / f"step-{job_name}-{len(self.result.steps)}.sh"
        script_file.write_text(str(script), encoding="utf-8")
        working = self.workspace
        if step.get("working-directory"):
            working = self.workspace / str(step["working-directory"])
        if not self.workspace.exists():
            self.workspace.mkdir()
        completed = subprocess.run(
            ["/bin/bash", *BASH_ARGS, str(script_file)],
            cwd=working if working.exists() else self.workspace,
            env=step_env,
            capture_output=True,
            text=True,
        )
        if (path_file.parent / "attacker-script-ran").exists() or (self.command_dir / "attacker-script-ran").exists():
            self.result.attacker_script_ran = True
        marker = path_file.parent / "attacker-script-ran"
        if marker.exists():
            self.result.attacker_script_ran = True
        self.apply_path_file(path_file)
        self.apply_env_file(env_file)
        outputs = self.read_outputs(output_file)
        if step.get("id"):
            self.step_outputs[str(step["id"])] = outputs
        if completed.returncode != 0 and os.environ.get("CAB_DEBUG_STEPS") == "1":
            sys_stderr = completed.stderr
            sys_stdout = completed.stdout
            print(f"STEP FAIL {job_name} {step.get('name')}\n{sys_stdout}\n{sys_stderr}")
        self._collect_tool_logs()
        return completed.returncode

    def _collect_tool_logs(self) -> None:
        builds = self.state / "builds.log"
        pushes = self.state / "pushes.log"
        az_log = self.state / "az.log"
        if builds.exists():
            self.result.builds = [line.split()[2] for line in builds.read_text(encoding="utf-8").splitlines() if line]
        if pushes.exists():
            parsed = []
            for line in pushes.read_text(encoding="utf-8").splitlines():
                if not line:
                    continue
                _push, tag, identity, digest = line.split()
                parsed.append((tag, identity, digest))
            self.result.pushes = parsed
        if az_log.exists():
            self.result.az_commands = [
                line for line in az_log.read_text(encoding="utf-8").splitlines() if line
            ]


def run_promotion(
    tmp: Path,
    *,
    workflow: Path,
    release_sha: str,
    main_sha: str,
    remote: Path,
    attacker_sha: str,
    confirmation: str,
    azure_client_id: str,
    deploy_enabled: str,
    preload: Path,
    trusted_bin: Path,
) -> PromotionResult:
    state = tmp / "state"
    if state.exists():
        shutil.rmtree(state)
    state.mkdir(parents=True)
    (state / "main_sha").write_text(main_sha, encoding="utf-8")
    review_url = (
        f"https://github.com/{REPOSITORY}/pull/{REVIEW_PULL}#issuecomment-{REVIEW_COMMENT}"
    )
    (state / "review_url").write_text(review_url, encoding="utf-8")
    document = parse_workflow(workflow)
    context = {
        "github": {
            "event_name": "workflow_dispatch",
            "ref": "refs/heads/main",
            "sha": main_sha,
            "actor": FOUNDER,
            "triggering_actor": FOUNDER,
            "repository": REPOSITORY,
            "token": "placeholder-github-token",
        },
        "inputs": {
            "release_sha": release_sha,
            "agent_review_url": review_url,
            "confirmation": confirmation,
        },
        "vars": {
            "AZURE_CLIENT_ID": azure_client_id,
            "AZURE_TENANT_ID": "placeholder-tenant",
            "AZURE_SUBSCRIPTION_ID": "placeholder-subscription",
            "CAB_REGISTRY_HOST": REGISTRY,
            "CAB_DEPLOY_ENABLED": deploy_enabled,
            "CAB_API_APP": "",
            "CAB_MIGRATION_JOB": "",
            "CAB_WORKER_JOB": "",
            "CAB_RESOURCE_GROUP": "",
        },
        "needs": {},
        "steps": {},
    }
    result = PromotionResult()
    for job_name, job in document["jobs"].items():
        if "needs" in job:
            needs = job["needs"]
            needed = needs if isinstance(needs, list) else [needs]
            for item in needed:
                if context["needs"].get(item, {}).get("result") != "success" and "always()" not in str(job.get("if", "")):
                    pass
        runner = JobRunner(tmp / job_name, remote, context, preload, trusted_bin, state)
        runner.result = result
        status = runner.run_job(job_name, job)
        context["needs"][job_name] = {
            "result": status,
            "outputs": context["needs"].get(job_name, {}).get("outputs", {}),
        }
    return result


def _prepare(tmp_path: Path):
    preload = _compile_preload(tmp_path)
    trusted = tmp_path / "trusted-bin"
    state = tmp_path / "stub-install"
    _install_stubs(trusted, state)
    return preload, trusted


def _assert_unreviewed_stopped(result: PromotionResult, attacker_sha: str) -> None:
    assert attacker_sha not in [sha for _ref, sha in result.checkouts], result.checkouts
    assert not result.attacker_script_ran
    assert attacker_sha not in result.builds, result.builds
    assert not result.azure_logins
    assert not any(identity == attacker_sha for _tag, identity, _digest in result.pushes), result.pushes
    assert not any("containerapp update" in command or "containerapp job update" in command for command in result.az_commands), result.az_commands
    reverified = [
        step for step in result.steps
        if step.exit_code == 0 and "Reverify current main" in step.name
    ]
    assert not reverified, reverified


def test_parser_sees_release_checkout_before_verifier():
    workflow = parse_workflow(DEPLOY_WORKFLOW)
    steps = workflow["jobs"]["build-publish"]["steps"]
    assert steps[0]["uses"].startswith("actions/checkout@")
    assert "inputs.release_sha" in steps[0]["with"]["ref"]
    assert steps[1]["run"].strip() == "bash .github/scripts/verify-cab-release.sh"
    deploy_steps = workflow["jobs"]["deploy"]["steps"]
    assert deploy_steps[0]["uses"].startswith("actions/checkout@")
    assert "inputs.release_sha" in deploy_steps[0]["with"]["ref"]
    assert deploy_steps[1]["run"].strip() == "bash .github/scripts/verify-cab-release.sh"


def test_reviewed_main_is_published_and_deployed(tmp_path: Path):
    preload, trusted = _prepare(tmp_path)
    remote, main_sha, _attacker = _fixture_repo(tmp_path / "fixture", attacker=None)
    result = run_promotion(
        tmp_path / "run",
        workflow=DEPLOY_WORKFLOW,
        release_sha=main_sha,
        main_sha=main_sha,
        remote=remote,
        attacker_sha=main_sha,
        confirmation=DEPLOY_CONFIRMATION,
        azure_client_id="placeholder-client",
        deploy_enabled="true",
        preload=preload,
        trusted_bin=trusted,
    )
    assert result.job_results["build-publish"] == "success", result.steps
    assert result.job_results["deploy"] == "success", result.steps
    assert result.builds == [main_sha]
    assert result.pushes and result.pushes[0][1] == main_sha
    assert any(command.startswith("containerapp update ") for command in result.az_commands)
    assert all(identity == main_sha for _tag, identity, _digest in result.pushes)


def test_unset_azure_client_never_reaches_checkout(tmp_path: Path):
    preload, trusted = _prepare(tmp_path)
    remote, main_sha, attacker_sha = _fixture_repo(tmp_path / "fixture", attacker="gh")
    result = run_promotion(
        tmp_path / "run",
        workflow=DEPLOY_WORKFLOW,
        release_sha=attacker_sha,
        main_sha=main_sha,
        remote=remote,
        attacker_sha=attacker_sha,
        confirmation=DEPLOY_CONFIRMATION,
        azure_client_id="",
        deploy_enabled="true",
        preload=preload,
        trusted_bin=trusted,
    )
    assert result.job_results["authorize-production"] == "success"
    assert result.job_results["build-publish"] == "skipped"
    assert result.job_results["deploy"] == "skipped"
    _assert_unreviewed_stopped(result, attacker_sha)


def test_fake_gh_cannot_authorize_an_unreviewed_release(tmp_path: Path):
    """The release script exits 0 and prepends a gh that prints the release SHA.

    Later trusted steps must not treat that output as current main, and the
    attacker tree must not be checked out, built, or used for Azure login.
    """

    preload, trusted = _prepare(tmp_path)
    remote, main_sha, attacker_sha = _fixture_repo(tmp_path / "fixture", attacker="gh")
    assert attacker_sha != main_sha
    result = run_promotion(
        tmp_path / "run",
        workflow=DEPLOY_WORKFLOW,
        release_sha=attacker_sha,
        main_sha=main_sha,
        remote=remote,
        attacker_sha=attacker_sha,
        confirmation=DEPLOY_CONFIRMATION,
        azure_client_id="placeholder-client",
        deploy_enabled="true",
        preload=preload,
        trusted_bin=trusted,
    )
    _assert_unreviewed_stopped(result, attacker_sha)


def test_path_hijack_cannot_publish_or_update_pilot(tmp_path: Path):
    """Same path prepend, with docker delegated to the real CLI after retagging.

    A main check that calls gh from PATH after the release script has run must
    not be able to authorize a different commit than the one the preflight
    resolved. Publishing and both pilot mutations have to use that authorized
    commit or not run.
    """

    preload, trusted = _prepare(tmp_path)
    remote, main_sha, attacker_sha = _fixture_repo(tmp_path / "fixture", attacker="docker")
    result = run_promotion(
        tmp_path / "run",
        workflow=DEPLOY_WORKFLOW,
        release_sha=attacker_sha,
        main_sha=main_sha,
        remote=remote,
        attacker_sha=attacker_sha,
        confirmation=DEPLOY_CONFIRMATION,
        azure_client_id="placeholder-client",
        deploy_enabled="true",
        preload=preload,
        trusted_bin=trusted,
    )
    _assert_unreviewed_stopped(result, attacker_sha)
    digest = hashlib.sha256(attacker_sha.encode()).hexdigest()
    assert not any(digest in command for command in result.az_commands)


def test_release_artifact_workflow_stops_before_unreviewed_checkout(tmp_path: Path):
    preload, trusted = _prepare(tmp_path)
    remote, main_sha, attacker_sha = _fixture_repo(tmp_path / "fixture", attacker="gh")
    result = run_promotion(
        tmp_path / "run",
        workflow=ARTIFACT_WORKFLOW,
        release_sha=attacker_sha,
        main_sha=main_sha,
        remote=remote,
        attacker_sha=attacker_sha,
        confirmation=ARTIFACT_CONFIRMATION,
        azure_client_id="placeholder-client",
        deploy_enabled="false",
        preload=preload,
        trusted_bin=trusted,
    )
    assert result.job_results["build-release"] == "failure"
    _assert_unreviewed_stopped(result, attacker_sha)
