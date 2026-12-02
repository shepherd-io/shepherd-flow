#!/usr/bin/env bash
# scripts/bundle/build.sh —— 构建 Shepherd 的**内置运行时 bundle**
#
# 设计：docs/design/bundled-runtime.md
#   bundle = `shepherd-bundle-<版本>-linux-x64.tar.zst`，内含
#     manifest.json          bundle 元信息（schema / 版本 / target / built_at / sizes / 摘要）
#     facts.json             与 Hermes 同构的包清单（schema / packages.uv / packages.python）
#     requirements.lock.txt  离线安装的锁定清单（运行期闭包 + 构建后端，带哈希）
#     dist/*.tar.gz          上游**原始**压缩包（来源可审：sha256 与上游一致）
#     uv-cache/              预热的 uv cache（没有它 `uv pip install --offline` 仍会想联网）
#
# 三条纪律
#   1) **单一真源**：所有 pin（Python 版本 / release / 产物名 / sha256、uv 版本 / sha256、
#      依赖清单）都从 `scripts/install.sh` 的默认值段读 —— 本脚本**不写第二份**。
#   2) **摘要只信 sha256**：上游产物落地前一律校验；facts.json 声明的是**原始压缩包**的摘要，
#      安装器解压前再核一遍（双层摘要）。
#   3) **可挂 CI**：`--check-drift` 只做漂移检查（改了依赖不重建 ⇒ 红），
#      `--lock-only` 只重生成锁定清单（提交用），两者都不需要下载 36 MB 的 Python。
#
# 用法
#   bash scripts/bundle/build.sh                 # 完整构建（下载 → 校验 → 预热 cache → 打包）
#   bash scripts/bundle/build.sh --check-drift   # 只查漂移（CI 用；不下载、不打包）
#   bash scripts/bundle/build.sh --lock-only     # 只重生成 requirements.lock.txt
#   bash scripts/bundle/build.sh --out dist --work .bundle-cache
#   bash scripts/bundle/build.sh --pin           # 构建后把摘要写进 scripts/bundle/bundle.sha256
#   bash scripts/bundle/build.sh --publish --publish-dir <站点 dist 目录>
#                                                # 构建 → 发布 → 线上验收（引导地址 + bundle）
#   bash scripts/bundle/build.sh --publish-only --publish-dir <站点 dist 目录>
#                                                # 不重建，只补发布已有产物 + 线上验收
#   bash scripts/bundle/build.sh --verify-publish # 只做线上验收（不构建、不发布）
#
# 发布相关环境变量（避免把实例路径写进仓库）：
#   SHEPHERD_PUBLISH_DIR       站点上 dist/ 的绝对路径（等价 --publish-dir）
#   SHEPHERD_PUBLISH_URL_BASE  线上站点基址（默认 https://shepherd-flow.io）
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
INSTALL_SH="$REPO_ROOT/scripts/install.sh"
PYPROJECT="$REPO_ROOT/pyproject.toml"
LOCK_FILE="$SCRIPT_DIR/requirements.lock.txt"
PIN_FILE="$SCRIPT_DIR/bundle.sha256"
PIN_GZ_FILE="$SCRIPT_DIR/bundle-gz.sha256"

OUT_DIR="$REPO_ROOT/dist"
WORK_DIR="$REPO_ROOT/.bundle-cache"
MODE="build"          # build | drift | lock | publish | verify
DO_PIN=0
DO_PUBLISH=0
VERIFY_FULL=0
PUBLISH_DIR="${SHEPHERD_PUBLISH_DIR:-}"
PUBLISH_URL_BASE="${SHEPHERD_PUBLISH_URL_BASE:-https://shepherd-flow.io}"
BUNDLE_NAME=""
BUNDLE_GZ_NAME=""
BUNDLE_SHA=""
BUNDLE_BYTES=""
BUNDLE_GZ_SHA=""
BUNDLE_GZ_BYTES=""

while [ $# -gt 0 ]; do
  case "$1" in
    --out)           OUT_DIR="${2:-}"; shift 2 ;;
    --work)          WORK_DIR="${2:-}"; shift 2 ;;
    --check-drift)   MODE="drift"; shift ;;
    --lock-only)     MODE="lock"; shift ;;
    --pin)           DO_PIN=1; shift ;;
    --publish)       DO_PUBLISH=1; shift ;;
    --publish-only)  MODE="publish"; shift ;;
    --publish-dir)   PUBLISH_DIR="${2:-}"; DO_PUBLISH=1; shift 2 ;;
    --publish-url)   PUBLISH_URL_BASE="${2:-}"; shift 2 ;;
    --verify-publish) MODE="verify"; shift ;;
    --verify-full)   VERIFY_FULL=1; shift ;;
    -h|--help)       sed -n '2,34p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) printf '未知参数: %s（-h 看用法）\n' "$1" >&2; exit 2 ;;
  esac
done

# 互斥：漂移检查 / 锁定清单不产出 bundle，不能顺带发布
if [ "$MODE" = "drift" ] || [ "$MODE" = "lock" ]; then
  [ "$DO_PUBLISH" -eq 0 ] || { printf '⛔ --publish 不能与 --check-drift / --lock-only 同用\n' >&2; exit 2; }
fi

die() { printf '⛔ %s\n' "$1" >&2; exit "${2:-1}"; }
say() { printf '%s\n' "$*"; }

# ── pin 读取（从 install.sh 的默认值段；单一真源）─────────────────────────
pin() {  # <变量名>
  local k="$1" v=""
  [ -f "$INSTALL_SH" ] || die "找不到 $INSTALL_SH"
  v="$(awk -F'"' -v key="$k" '$0 ~ ("^" key "=") { print $2; exit }' "$INSTALL_SH")"
  [ -n "$v" ] || die "install.sh 的默认值段里没有 ${k}=…（pin 的唯一真源在那边）"
  printf '%s' "$v"
}

PY_VERSION="$(pin PY_PIN_VERSION)"
PY_RELEASE="$(pin PY_PIN_RELEASE)"
PY_TARBALL="$(pin PY_PIN_TARBALL)"
PY_SHA="$(pin PY_PIN_SHA256)"
PY_ENTRY="$(pin PY_ENTRY)"
UV_VERSION="$(pin UV_PIN_VERSION)"
UV_ENTRY="$(pin UV_ENTRY)"
UV_SHA="$(pin UV_SHA_LINUX_X86_64)"
BUNDLE_TARGET="$(pin BUNDLE_TARGET)"
BUNDLE_UPS_TARGET="$(pin BUNDLE_UPSTREAM_TARGET)"
BUNDLE_DEPS="$(pin BUNDLE_DEPS)"

# 上游 release 里的**下载文件名** ≠ bundle 里的**落盘文件名**：
#   上游：uv-x86_64-unknown-linux-gnu.tar.gz；bundle 内：uv-0.12.3-x86_64-unknown-linux-gnu.tar.gz
# （设计 §4 的 dist/ 布局带版本号，便于人工审；来源仍是同一份上游产物，摘要不变）
UV_URL_NAME="uv-${BUNDLE_UPS_TARGET}.tar.gz"
UV_TARBALL="uv-${UV_VERSION}-${BUNDLE_UPS_TARGET}.tar.gz"
PY_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PY_RELEASE}/${PY_TARBALL}"
UV_URL="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/${UV_URL_NAME}"

command -v python3 >/dev/null 2>&1 || die "构建需要 python3（生成 manifest/facts 的 JSON）"
command -v sha256sum >/dev/null 2>&1 || die "构建需要 sha256sum（摘要闸门）"
command -v tar >/dev/null 2>&1 || die "构建需要 tar"
command -v zstd >/dev/null 2>&1 || die "构建需要 zstd（bundle 是 .tar.zst）——apt install zstd"

# ── pyproject 真值（依赖集 / 构建后端）────────────────────────────────────
# 用 python3 的 tomllib 读，不在这里用正则猜 TOML。
read_pyproject() {  # <字段名> -> 一行一个
  python3 - "$PYPROJECT" "$1" <<'PY'
import sys, tomllib
path, what = sys.argv[1], sys.argv[2]
with open(path, "rb") as fh:
    data = tomllib.load(fh)
proj = data.get("project", {})
if what == "deps":
    for d in proj.get("dependencies", []):
        print(d)
elif what == "build":
    for d in data.get("build-system", {}).get("requires", []):
        print(d)
elif what == "version":
    print(proj.get("version", ""))
elif what == "name":
    print(proj.get("name", ""))
else:
    raise SystemExit(f"unknown field {what}")
PY
}

norm_name() {  # 依赖声明 → 规范名（去版本约束 / extras / 空格）
  python3 - "$1" <<'PY'
import re, sys
raw = sys.argv[1].strip()
m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", raw)
name = m.group(1) if m else raw
print(re.sub(r"[-_.]+", "-", name).lower())
PY
}

# ── 漂移检查（CI 闸门：改一条依赖不重建清单 ⇒ 红）────────────────────────
check_drift() {
  local rc=0
  say "── 漂移检查（pyproject ↔ install.sh BUNDLE_DEPS ↔ 锁定清单）"
  local -a proj=() pins=() lockn=()
  mapfile -t proj < <(read_pyproject deps | while IFS= read -r d; do norm_name "$d"; done)
  for d in $BUNDLE_DEPS; do pins+=("$(norm_name "$d")"); done

  if [ ! -f "$LOCK_FILE" ]; then
    say "✗ 锁定清单不存在：$LOCK_FILE（跑 bash scripts/bundle/build.sh --lock-only 生成）"
    return 1
  fi
  mapfile -t lockn < <(awk '/^[A-Za-z0-9]/ { print $1 }' "$LOCK_FILE" \
    | sed 's/\[.*//; s/[=<>!].*//' \
    | while IFS= read -r n; do norm_name "$n"; done)

  # ① pyproject 的依赖集 == install.sh 里那份（两份真值就是漂移的起点）
  local a b
  for a in "${proj[@]}"; do
    local found=0
    for b in ${pins[@]+"${pins[@]}"}; do [ "$a" = "$b" ] && found=1 && break; done
    if [ "$found" -ne 1 ]; then
      say "✗ pyproject 有依赖 ${a}，install.sh 的 BUNDLE_DEPS 里没有 ⇒ 更新 BUNDLE_DEPS"
      rc=1
    fi
  done
  for b in ${pins[@]+"${pins[@]}"}; do
    local found=0
    for a in ${proj[@]+"${proj[@]}"}; do [ "$a" = "$b" ] && found=1 && break; done
    if [ "$found" -ne 1 ]; then
      say "✗ install.sh 的 BUNDLE_DEPS 有 ${b}，pyproject 里没有 ⇒ 删掉或补进 pyproject"
      rc=1
    fi
  done

  # ② 锁定清单必须覆盖每一个运行期依赖（改了依赖没重建清单 ⇒ 这里红）
  for a in "${proj[@]}"; do
    local found=0
    for b in ${lockn[@]+"${lockn[@]}"}; do [ "$a" = "$b" ] && found=1 && break; done
    if [ "$found" -ne 1 ]; then
      say "✗ 锁定清单缺 ${a} ⇒ 跑 bash scripts/bundle/build.sh --lock-only 重建（CI 会一直红）"
      rc=1
    fi
  done

  # ③ 构建后端也必须在清单里（离线 editable 安装用 --no-build-isolation，靠它）
  local be
  while IFS= read -r be; do
    [ -n "$be" ] || continue
    local bn
    bn="$(norm_name "$be")"
    local found=0
    for b in ${lockn[@]+"${lockn[@]}"}; do [ "$bn" = "$b" ] && found=1 && break; done
    if [ "$found" -ne 1 ]; then
      say "✗ 锁定清单缺构建后端 ${bn}（离线 editable 安装会失败）⇒ 重建清单"
      rc=1
    fi
  done < <(read_pyproject build)

  if [ "$rc" -eq 0 ]; then
    say "✓ 无漂移：pyproject / install.sh / 锁定清单 三者一致（${#proj[@]} 个顶层依赖）"
  fi
  return "$rc"
}

# ── 锁定清单 ─────────────────────────────────────────────────────────────
# 从仓库的 uv.lock 导出**运行期闭包**（`--no-dev --no-emit-project --frozen`）：
# uv.lock 是依赖集的唯一出处（见 .gitignore 的注释），这里只做投影，不重新解析。
write_lock() {
  local uv="$1" tmp=""
  tmp="$(mktemp)"
  # uv 从**仓库根**找 pyproject/uv.lock（--frozen：lock 与 pyproject 不同步就失败，不偷偷改锁）
  ( cd "$REPO_ROOT" && "$uv" export --frozen --format requirements-txt --no-dev --no-emit-project --quiet >"$tmp" ) \
    || { rm -f "$tmp"; die "uv export 失败（uv.lock 与 pyproject 不同步？先 uv lock）" 1; }
  {
    printf '# 运行期依赖闭包（由 scripts/bundle/build.sh 从 uv.lock 导出，勿手改）\n'
    printf '# 重新生成：bash scripts/bundle/build.sh --lock-only\n'
    sed -e '/^# This file was autogenerated/d' -e '/^#    uv export/d' "$tmp"
    printf '\n# 构建后端（[build-system].requires；离线 editable 安装走 --no-build-isolation 靠它）\n'
    read_pyproject build
  } >"$LOCK_FILE.tmp.$$"
  mv -f "$LOCK_FILE.tmp.$$" "$LOCK_FILE"
  rm -f "$tmp"
  say "✓ 锁定清单：$LOCK_FILE（$(grep -cE '^[A-Za-z0-9]' "$LOCK_FILE") 行依赖）"
}

# ── 下载 + 校验 ──────────────────────────────────────────────────────────
fetch_verified() {  # <url> <out> <sha256> <标签>
  local url="$1" out="$2" want="$3" label="$4" got=""
  mkdir -p "$(dirname -- "$out")"
  if [ -f "$out" ]; then
    got="$(sha256sum "$out" | cut -d' ' -f1)"
    if [ "$got" = "$want" ]; then
      say "✓ ${label}：复用已下载产物（sha256 ${got:0:12}…）"
      return 0
    fi
    say "  ${label}：本地产物摘要不符（${got:0:12}… ≠ ${want:0:12}…）⇒ 重新下载"
    rm -f "$out"
  fi
  say "↓ ${label}：$url"
  if ! curl -LsSf "$url" -o "$out.part"; then
    rm -f "$out.part"
    die "${label} 下载失败：$url" 1
  fi
  got="$(sha256sum "$out.part" | cut -d' ' -f1)"
  if [ "$got" != "$want" ]; then
    rm -f "$out.part"
    die "${label} 摘要不符：期望 $want，实得 $got（传输截断 / 上游产物变了）" 1
  fi
  mv -f "$out.part" "$out"
  say "✓ ${label}：sha256 校验通过（$(du -h "$out" | cut -f1)）"
}

json_facts() {  # <out> <py_dist_sha> <uv_dist_sha>
  python3 - "$1" "$2" "$3" \
    "$BUNDLE_TARGET" "$BUNDLE_UPS_TARGET" "$PY_VERSION" "$PY_ENTRY" "$PY_TARBALL" "$PY_SHA" \
    "$UV_VERSION" "$UV_ENTRY" "$UV_TARBALL" "$UV_SHA" <<'PY'
import json, sys
(out, py_art, uv_art, target, ups, pyver, pyentry, pytar, pysha,
 uvver, uventry, uvtar, uvsha) = sys.argv[1:14]
facts = {
    "schema": 2,
    "target": target,
    "upstream_target": ups,
    # env：安装器按它把离线依赖挂到实例目录（相对 $SHEPHERD_HOME/tools/）
    "env": {"UV_CACHE_DIR": "uv-cache", "UV_OFFLINE": "1"},
    "packages": {
        "uv": {
            "version": uvver,
            "target": ups,
            "entry": uventry,
            "bin": "uv",
            # artifacts[sha256]：**上游原始压缩包**的摘要（安装器只信摘要，不信文件名）
            "artifacts": {uvtar: uvsha},
            "digest": f"sha256:{uvsha}",
        },
        "python": {
            "version": pyver,
            "target": ups,
            "entry": pyentry,
            "bin": "bin/python3",
            "artifacts": {pytar: pysha},
            "digest": f"sha256:{pysha}",
        },
    },
}
with open(out, "w", encoding="utf-8") as fh:
    json.dump(facts, fh, indent=2, ensure_ascii=False)
    fh.write("\n")
PY
}

json_manifest() {  # <out> <py_dist_sha> <uv_dist_sha> <lock_sha> <bundle_bytes> <dist_bytes> <cache_bytes> <tools_bytes>
  python3 - "$1" "$2" "$3" "$4" "$5" "$6" "$7" "$8" \
    "$(read_pyproject version)" "$BUNDLE_TARGET" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    "$PY_VERSION" "$PY_ENTRY" "$PY_TARBALL" "$PY_SHA" \
    "$UV_VERSION" "$UV_ENTRY" "$UV_TARBALL" "$UV_SHA" "$(grep -cE '^[A-Za-z0-9]' "$LOCK_FILE")" <<'PY'
import json, sys
(out, py_art, uv_art, lock_sha, bundle_bytes, dist_bytes, cache_bytes, tools_bytes,
 sheep_ver, target, built_at, pyver, pyentry, pytar, pysha,
 uvver, uventry, uvtar, uvsha, lock_count) = sys.argv[1:21]
manifest = {
    "schema": 2,
    "shepherd_version": sheep_ver,
    "target": target,
    "built_at": built_at,
    "python": {"version": pyver, "entry": pyentry, "artifact": pytar, "sha256": pysha},
    "uv": {"version": uvver, "entry": uventry, "artifact": uvtar, "sha256": uvsha},
    "requirements": {"file": "requirements.lock.txt", "count": int(lock_count), "sha256": lock_sha},
    # 体积构建时**实测**写入（设计 §6）
    "sizes": {
        "bundle_bytes": int(bundle_bytes),
        "dist_bytes": int(dist_bytes),
        "uv_cache_bytes": int(cache_bytes),
        "tools_bytes": int(tools_bytes),
    },
}
with open(out, "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, indent=2, ensure_ascii=False)
    fh.write("\n")
PY
}

dir_bytes() { du -sb "$1" 2>/dev/null | cut -f1; }

# ── 发布（产物 → 站点 dist/）──────────────────────────────────────────────
# 防复发：发布不是「记得手动 cp」的动作，而是构建流水线的一部分。
# 站点路径按实例配置（--publish-dir / SHEPHERD_PUBLISH_DIR），仓库不写死绝对路径。
# 发布单件：产物 + 边车，原子写入；pin 必须与产物一致
publish_one() {  # <名字> <pin 文件>
  local name="$1" pinfile="$2"
  local src="$OUT_DIR/$name"
  [ -f "$src" ] || die "产物不存在：$src（先构建；若用了 --out，请指向同一目录）" 1

  local sha="" bytes="" pin=""
  sha="$(sha256sum "$src" | cut -d' ' -f1)"
  bytes="$(stat -c %s "$src")"

  # 产物与 pin 必须是一对：否则安装器会在摘要闸门拒绝，此时不该先发上去
  if [ -f "$pinfile" ]; then
    pin="$(awk 'NF { print $1; exit }' "$pinfile")"
    [ "$pin" = "$sha" ] || die "产物与 pin 不一致：$name 产物 $sha ≠ pin $pin（先 --pin 或换产物）" 1
  fi

  mkdir -p "$PUBLISH_DIR"
  local dst="$PUBLISH_DIR/$name"
  local tmp="$dst.part.$$"
  cp -f "$src" "$tmp"
  local got=""
  got="$(sha256sum "$tmp" | cut -d' ' -f1)"
  if [ "$got" != "$sha" ]; then
    rm -f "$tmp"
    die "发布副本摘要不符：$name $got ≠ $sha（已拒绝落盘）" 1
  fi
  chmod 644 "$tmp"
  mv -f "$tmp" "$dst"

  # 边车摘要与产物同批写入（临时文件 + 原子替换，避免读到半个文件）
  printf '%s  %s\n' "$sha" "$name" >"$dst.sha256.part.$$"
  chmod 644 "$dst.sha256.part.$$"
  mv -f "$dst.sha256.part.$$" "$dst.sha256"

  say "✓ 已发布：$dst"
  say "  sha256：$sha"
}

publish_artifact() {
  [ -n "$PUBLISH_DIR" ] || die "发布需要目标目录：--publish-dir <dir> 或 SHEPHERD_PUBLISH_DIR=<dir>" 2
  [ -f "$OUT_DIR/$BUNDLE_GZ_NAME" ] || die "缺少 gzip 兜底产物：$OUT_DIR/$BUNDLE_GZ_NAME（先构建）" 1

  say ""
  publish_one "$BUNDLE_NAME" "$PIN_FILE"
  publish_one "$BUNDLE_GZ_NAME" "$PIN_GZ_FILE"

  BUNDLE_SHA="$(sha256sum "$OUT_DIR/$BUNDLE_NAME" | cut -d' ' -f1)"
  BUNDLE_BYTES="$(stat -c %s "$OUT_DIR/$BUNDLE_NAME")"
  BUNDLE_GZ_SHA="$(sha256sum "$OUT_DIR/$BUNDLE_GZ_NAME" | cut -d' ' -f1)"
  BUNDLE_GZ_BYTES="$(stat -c %s "$OUT_DIR/$BUNDLE_GZ_NAME")"

  # 汇总清单：镜像站 / 离线分发只认 SHA256SUMS 也能校验两份产物
  local sums="$PUBLISH_DIR/SHA256SUMS" tmp="$sums.part.$$"
  {
    printf '%s  %s\n' "$BUNDLE_SHA" "$BUNDLE_NAME"
    printf '%s  %s\n' "$BUNDLE_GZ_SHA" "$BUNDLE_GZ_NAME"
  } >"$tmp"
  chmod 644 "$tmp"
  mv -f "$tmp" "$sums"
  say "✓ 已更新：$sums（两份）"
}

# ── 线上验收（发布地址真能下载才算发完）────────────────────────────────────
# 覆盖三个入口：牧羊人引导 / 牧笛引导 / bundle 本体。只看 200 不够：
#   - 引导文件校验首行 shebang（防被反代或错误页顶替）
#   - bundle 校验体积 + 边车摘要（防旧文件、截断、发错版本）
http_code() {  # <url>
  local c=""
  c="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 -I "$1" 2>/dev/null || true)"
  printf '%s' "${c:-000}"
}

http_length() {  # <url> -> Content-Length（取不到则为空）
  curl -sS -I --max-time 20 "$1" 2>/dev/null \
    | awk 'BEGIN { IGNORECASE=1 } /^content-length:/ { gsub("\r", "", $2); print $2; exit }'
}

verify_one() {  # <base> <名字> <pin 文件> [期望 sha] [期望字节]
  local base="$1" name="$2" pinfile="$3" want_sha="${4:-}" want_bytes="${5:-}"
  local url_bundle="$base/dist/$name" url_sidecar="$url_bundle.sha256"
  local local_file="$OUT_DIR/$name" rc=0

  # 期望摘要：本次发布值 → 本地产物 → pin
  if [ -z "$want_sha" ] && [ -f "$local_file" ]; then
    want_sha="$(sha256sum "$local_file" | cut -d' ' -f1)"
    want_bytes="$(stat -c %s "$local_file")"
  fi
  if [ -z "$want_sha" ] && [ -f "$pinfile" ]; then
    want_sha="$(awk 'NF { print $1; exit }' "$pinfile")"
  fi
  if [ -z "$want_sha" ]; then
    say "   ✗ $name：缺少期望摘要（本地既无 $local_file 也没有 $pinfile）"
    return 1
  fi

  # ① 本体：200 + 体积
  local code="" got_len=""
  code="$(http_code "$url_bundle")"
  got_len="$(http_length "$url_bundle")"
  if [ "$code" != "200" ]; then
    say "   ✗ $url_bundle → HTTP $code"
    rc=1
  elif [ -n "$want_bytes" ] && [ -n "$got_len" ] && [ "$got_len" != "$want_bytes" ]; then
    say "   ✗ $name 体积不符：线上 $got_len B ≠ 本地 $want_bytes B（旧文件 / 截断）"
    rc=1
  else
    say "   ✓ $name → 200（${got_len:-?} B）"
  fi

  # ② 边车摘要：内容必须与期望摘要一致
  code="$(http_code "$url_sidecar")"
  local served_sha=""
  served_sha="$(curl -sS --max-time 20 "$url_sidecar" 2>/dev/null | awk 'NF { print $1; exit }' || true)"
  if [ "$code" != "200" ]; then
    say "   ✗ $url_sidecar → HTTP $code"
    rc=1
  elif [ "$served_sha" != "$want_sha" ]; then
    say "   ✗ $name 线上摘要与期望不符：${served_sha:-空} ≠ $want_sha"
    rc=1
  else
    say "   ✓ $name 边车摘要一致（${want_sha:0:12}…）"
  fi

  # ③ 可选：整包下载后算摘要（--verify-full，慢但最硬）
  if [ "$VERIFY_FULL" -eq 1 ]; then
    local tmp=""
    tmp="$(mktemp "${TMPDIR:-/tmp}/shepherd-verify.XXXXXX")"
    if curl -sS --max-time 600 "$url_bundle" -o "$tmp"; then
      local got_sha=""
      got_sha="$(sha256sum "$tmp" | cut -d' ' -f1)"
      if [ "$got_sha" = "$want_sha" ]; then
        say "   ✓ $name 整包下载摘要一致（$(numfmt --to=iec "$(stat -c %s "$tmp")" 2>/dev/null || stat -c %s "$tmp")）"
      else
        say "   ✗ $name 整包下载摘要不符：$got_sha ≠ $want_sha"
        rc=1
      fi
    else
      say "   ✗ $name 整包下载失败：$url_bundle"
      rc=1
    fi
    rm -f "$tmp"
  fi

  return "$rc"
}

verify_publish() {
  command -v curl >/dev/null 2>&1 || die "线上验收需要 curl" 1
  local base="${PUBLISH_URL_BASE%/}"
  local url_boot="$base/install.sh"
  local url_flute="$base/flute/install.sh"
  local rc=0

  say ""
  say "── 线上验收：$base"
  say "   产物：$BUNDLE_NAME + $BUNDLE_GZ_NAME"

  # ① 两个引导文件
  local u code body
  for u in "$url_boot" "$url_flute"; do
    code="$(http_code "$u")"
    body="$(curl -sS --max-time 20 "$u" 2>/dev/null | head -c 64 || true)"
    if [ "$code" != "200" ]; then
      say "   ✗ $u → HTTP $code"
      rc=1
    elif ! printf '%s' "$body" | grep -q '^#!/usr/bin/env bash'; then
      say "   ✗ $u → 200 但内容不是 bash 引导脚本（错误页 / 反代遮蔽？）"
      rc=1
    else
      say "   ✓ $u → 200（引导脚本）"
    fi
  done

  # ② 两份产物各自：200 + 体积 + 边车摘要（+ 可选整包）
  verify_one "$base" "$BUNDLE_NAME" "$PIN_FILE" "${BUNDLE_SHA:-}" "${BUNDLE_BYTES:-}" || rc=1
  verify_one "$base" "$BUNDLE_GZ_NAME" "$PIN_GZ_FILE" "${BUNDLE_GZ_SHA:-}" "${BUNDLE_GZ_BYTES:-}" || rc=1

  # ③ 汇总清单：mirror / 离线分发按 SHA256SUMS 校验时，两份都必须登记
  local url_sums="$base/dist/SHA256SUMS" sums_body=""
  code="$(http_code "$url_sums")"
  sums_body="$(curl -sS --max-time 20 "$url_sums" 2>/dev/null || true)"
  if [ "$code" != "200" ]; then
    say "   ✗ $url_sums → HTTP $code"
    rc=1
  elif ! printf '%s' "$sums_body" | grep -q "$BUNDLE_NAME" \
    || ! printf '%s' "$sums_body" | grep -q "$BUNDLE_GZ_NAME"; then
    say "   ✗ SHA256SUMS 未同时登记两份产物"
    rc=1
  else
    say "   ✓ SHA256SUMS（两份）"
  fi

  if [ "$rc" -eq 0 ]; then
    say "✅ 发布验收通过"
  else
    say "⛔ 发布验收未通过（见上）"
  fi
  return "$rc"
}

# ── main ─────────────────────────────────────────────────────────────────
say "🐑 Shepherd 内置运行时 bundle · 构建"
say "   pin：Python ${PY_VERSION}（${PY_RELEASE}）· uv ${UV_VERSION} · target ${BUNDLE_TARGET}"
say "   仓库：$REPO_ROOT"
say ""

BUNDLE_BASE="shepherd-bundle-$(read_pyproject version)-${BUNDLE_TARGET}"
BUNDLE_NAME="$BUNDLE_BASE.tar.zst"
BUNDLE_GZ_NAME="$BUNDLE_BASE.tar.gz"

if [ "$MODE" = "drift" ]; then
  check_drift
  exit $?
fi

# --verify-publish：不构建、不发布，只按当前版本名做线上验收
if [ "$MODE" = "verify" ]; then
  verify_publish
  exit $?
fi

# --publish-only：补发布已有产物（产物在 --out 指定目录）
if [ "$MODE" = "publish" ]; then
  publish_artifact
  verify_publish
  exit $?
fi

mkdir -p "$WORK_DIR" "$OUT_DIR"
UV_BIN="$WORK_DIR/uv-${UV_VERSION}/uv"

if [ "$MODE" = "lock" ]; then
  if [ ! -x "$UV_BIN" ]; then
    fetch_verified "$UV_URL" "$WORK_DIR/$UV_URL_NAME" "$UV_SHA" "uv ${UV_VERSION} 产物"
    rm -rf "$WORK_DIR/uv-${UV_VERSION}"
    mkdir -p "$WORK_DIR/uv-${UV_VERSION}"
    tar -xzf "$WORK_DIR/$UV_URL_NAME" -C "$WORK_DIR/uv-${UV_VERSION}" --strip-components=1
  fi
  write_lock "$UV_BIN"
  check_drift
  exit $?
fi

# 1) 上游产物（下载 + sha256）
fetch_verified "$UV_URL" "$WORK_DIR/$UV_URL_NAME" "$UV_SHA" "uv ${UV_VERSION} 产物"
fetch_verified "$PY_URL" "$WORK_DIR/$PY_TARBALL" "$PY_SHA" "Python ${PY_VERSION} 产物"

rm -rf "$WORK_DIR/uv-${UV_VERSION}"
mkdir -p "$WORK_DIR/uv-${UV_VERSION}"
tar -xzf "$WORK_DIR/$UV_URL_NAME" -C "$WORK_DIR/uv-${UV_VERSION}" --strip-components=1
[ -x "$UV_BIN" ] || die "解出来的 uv 不可执行：$UV_BIN"

# 2) 锁定清单（从 uv.lock 投影；随后立刻查漂移 —— 改依赖不重建就红）
write_lock "$UV_BIN"
check_drift || die "依赖漂移：先修上面的差异再构建（这正是 CI 要红的那一条）" 1

# 3) 预热 uv cache（用**内置解释器**跑，保证 cache 与安装时的平台/解释器一致）
say ""
say "── 预热 uv cache（依赖闭包 → $WORK_DIR/bundle/uv-cache）"
rm -rf "$WORK_DIR/py-${PY_VERSION}" "$WORK_DIR/bundle" "$WORK_DIR/warm-target"
mkdir -p "$WORK_DIR/py-${PY_VERSION}" "$WORK_DIR/bundle/uv-cache" "$WORK_DIR/bundle/dist"
tar -xzf "$WORK_DIR/$PY_TARBALL" -C "$WORK_DIR/py-${PY_VERSION}" --strip-components=1
PY_BIN="$WORK_DIR/py-${PY_VERSION}/bin/python3"
"$PY_BIN" -V

cp -f "$WORK_DIR/$PY_TARBALL" "$WORK_DIR/bundle/dist/$PY_TARBALL"
cp -f "$WORK_DIR/$UV_URL_NAME" "$WORK_DIR/bundle/dist/$UV_TARBALL"
cp -f "$LOCK_FILE" "$WORK_DIR/bundle/requirements.lock.txt"

# --target 装到一次性的目录里：只为把 wheel 与解析元数据灌进 cache，装完即删
UV_CACHE_DIR="$WORK_DIR/bundle/uv-cache" "$UV_BIN" pip install --quiet \
  --python "$PY_BIN" --target "$WORK_DIR/warm-target" -r "$LOCK_FILE"
rm -rf "$WORK_DIR/warm-target"
say "✓ cache 预热完成（$(du -sh "$WORK_DIR/bundle/uv-cache" | cut -f1)）"

# 4) manifest / facts
PY_DIST_SHA="$(sha256sum "$WORK_DIR/bundle/dist/$PY_TARBALL" | cut -d' ' -f1)"
UV_DIST_SHA="$(sha256sum "$WORK_DIR/bundle/dist/$UV_TARBALL" | cut -d' ' -f1)"
LOCK_SHA="$(sha256sum "$LOCK_FILE" | cut -d' ' -f1)"
json_facts "$WORK_DIR/bundle/facts.json" "$PY_DIST_SHA" "$UV_DIST_SHA"
# 解压后体积（tools/ 口径）：python 解压树 + uv 解压树，实测写入
TOOLS_BYTES=$(( $(dir_bytes "$WORK_DIR/py-${PY_VERSION}") + $(dir_bytes "$WORK_DIR/uv-${UV_VERSION}") ))
json_manifest "$WORK_DIR/bundle/manifest.json" "$PY_DIST_SHA" "$UV_DIST_SHA" "$LOCK_SHA" \
  0 "$(dir_bytes "$WORK_DIR/bundle/dist")" "$(dir_bytes "$WORK_DIR/bundle/uv-cache")" "$TOOLS_BYTES"

# 5) 打包（可复现：固定排序 / mtime / 属主）
say ""
say "── 打包 $BUNDLE_NAME（zstd -19）+ $BUNDLE_GZ_NAME（gzip -9）"

# 同一份 tar 压两种格式：zstd 优先（更小、更快），gzip 兜底（目标机不需要额外工具）。
# tar 先落到临时文件：压两遍若各自遍历目录，内容可能不一致（manifest 已回填，但顺序/元数据仍可能漂）。
TAR_TMP="$WORK_DIR/bundle.tar"
bundle_tar() {
  ( cd "$WORK_DIR/bundle" && tar -cf - --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner . )
}

bundle_tar >"$TAR_TMP"
zstd -19 -T0 -q -f "$TAR_TMP" -o "$OUT_DIR/$BUNDLE_NAME.part"
mv -f "$OUT_DIR/$BUNDLE_NAME.part" "$OUT_DIR/$BUNDLE_NAME"
BUNDLE_BYTES="$(stat -c %s "$OUT_DIR/$BUNDLE_NAME")"

# 体积是**打包后**才知道的：回填 manifest 并重打一次（manifest 自身很小，几乎不改体积）
json_manifest "$WORK_DIR/bundle/manifest.json" "$PY_DIST_SHA" "$UV_DIST_SHA" "$LOCK_SHA" \
  "$BUNDLE_BYTES" "$(dir_bytes "$WORK_DIR/bundle/dist")" "$(dir_bytes "$WORK_DIR/bundle/uv-cache")" "$TOOLS_BYTES"
bundle_tar >"$TAR_TMP"
zstd -19 -T0 -q -f "$TAR_TMP" -o "$OUT_DIR/$BUNDLE_NAME.part"
mv -f "$OUT_DIR/$BUNDLE_NAME.part" "$OUT_DIR/$BUNDLE_NAME"
BUNDLE_BYTES="$(stat -c %s "$OUT_DIR/$BUNDLE_NAME")"
BUNDLE_SHA="$(sha256sum "$OUT_DIR/$BUNDLE_NAME" | cut -d' ' -f1)"

# gzip 伴生：与 zstd 同一份 tar，`-n` 去掉时间戳与文件名，保证可复现
gzip -9 -n -c "$TAR_TMP" >"$OUT_DIR/$BUNDLE_GZ_NAME.part"
mv -f "$OUT_DIR/$BUNDLE_GZ_NAME.part" "$OUT_DIR/$BUNDLE_GZ_NAME"
BUNDLE_GZ_BYTES="$(stat -c %s "$OUT_DIR/$BUNDLE_GZ_NAME")"
BUNDLE_GZ_SHA="$(sha256sum "$OUT_DIR/$BUNDLE_GZ_NAME" | cut -d' ' -f1)"
rm -f "$TAR_TMP"

# 边车摘要（安装器的摘要闸门取它；发布时一并上传）
printf '%s  %s\n' "$BUNDLE_SHA" "$BUNDLE_NAME" >"$OUT_DIR/$BUNDLE_NAME.sha256"
printf '%s  %s\n' "$BUNDLE_GZ_SHA" "$BUNDLE_GZ_NAME" >"$OUT_DIR/$BUNDLE_GZ_NAME.sha256"

if [ "$DO_PIN" -eq 1 ]; then
  printf '%s\n' "$BUNDLE_SHA" >"$PIN_FILE"
  printf '%s\n' "$BUNDLE_GZ_SHA" >"$PIN_GZ_FILE"
  say "✓ 已回填发布 pin：$PIN_FILE / $PIN_GZ_FILE（= install.sh 的 BUNDLE_PIN_SHA256 / BUNDLE_GZ_PIN_SHA256 取值）"
fi

say ""
say "✅ bundle 构建完成"
say "   产物：$OUT_DIR/$BUNDLE_NAME（$(numfmt --to=iec "$BUNDLE_BYTES" 2>/dev/null || printf '%s B' "$BUNDLE_BYTES")）"
say "   sha256：$BUNDLE_SHA"
say "   兜底：$OUT_DIR/$BUNDLE_GZ_NAME（$(numfmt --to=iec "$BUNDLE_GZ_BYTES" 2>/dev/null || printf '%s B' "$BUNDLE_GZ_BYTES")）"
say "   sha256：$BUNDLE_GZ_SHA"
say "   明细：dist=$(du -sh "$WORK_DIR/bundle/dist" | cut -f1) · uv-cache=$(du -sh "$WORK_DIR/bundle/uv-cache" | cut -f1) · 解压后 tools=$(du -sh "$WORK_DIR/py-${PY_VERSION}" | cut -f1)+$(du -sh "$WORK_DIR/uv-${UV_VERSION}" | cut -f1)"
say "   自检：bash scripts/install.sh bundle --bundle '$OUT_DIR/$BUNDLE_NAME'"

# 6) 发布 + 线上验收（--publish；构建即发布，避免产物停在本地没人发）
if [ "$DO_PUBLISH" -eq 1 ]; then
  publish_artifact
  verify_publish || die "发布完成但线上验收失败：产物已在站点目录，先按上面逐条排（不要宣布发版成功）" 25
fi
