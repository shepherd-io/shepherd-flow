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
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
INSTALL_SH="$REPO_ROOT/scripts/install.sh"
PYPROJECT="$REPO_ROOT/pyproject.toml"
LOCK_FILE="$SCRIPT_DIR/requirements.lock.txt"
PIN_FILE="$SCRIPT_DIR/bundle.sha256"

OUT_DIR="$REPO_ROOT/dist"
WORK_DIR="$REPO_ROOT/.bundle-cache"
MODE="build"          # build | drift | lock
DO_PIN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --out)          OUT_DIR="${2:-}"; shift 2 ;;
    --work)         WORK_DIR="${2:-}"; shift 2 ;;
    --check-drift)  MODE="drift"; shift ;;
    --lock-only)    MODE="lock"; shift ;;
    --pin)          DO_PIN=1; shift ;;
    -h|--help)      sed -n '2,30p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) printf '未知参数: %s（-h 看用法）\n' "$1" >&2; exit 2 ;;
  esac
done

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

# ── main ─────────────────────────────────────────────────────────────────
say "🐑 Shepherd 内置运行时 bundle · 构建"
say "   pin：Python ${PY_VERSION}（${PY_RELEASE}）· uv ${UV_VERSION} · target ${BUNDLE_TARGET}"
say "   仓库：$REPO_ROOT"
say ""

if [ "$MODE" = "drift" ]; then
  check_drift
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
BUNDLE_NAME="shepherd-bundle-$(read_pyproject version)-${BUNDLE_TARGET}.tar.zst"
say ""
say "── 打包 $BUNDLE_NAME（zstd -19）"
( cd "$WORK_DIR/bundle" && tar -cf - --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner . ) \
  | zstd -19 -T0 -q -o "$OUT_DIR/$BUNDLE_NAME.part"
mv -f "$OUT_DIR/$BUNDLE_NAME.part" "$OUT_DIR/$BUNDLE_NAME"
BUNDLE_BYTES="$(stat -c %s "$OUT_DIR/$BUNDLE_NAME")"
BUNDLE_SHA="$(sha256sum "$OUT_DIR/$BUNDLE_NAME" | cut -d' ' -f1)"

# 体积是**打包后**才知道的：回填 manifest 并重打一次（manifest 自身很小，几乎不改体积）
json_manifest "$WORK_DIR/bundle/manifest.json" "$PY_DIST_SHA" "$UV_DIST_SHA" "$LOCK_SHA" \
  "$BUNDLE_BYTES" "$(dir_bytes "$WORK_DIR/bundle/dist")" "$(dir_bytes "$WORK_DIR/bundle/uv-cache")" "$TOOLS_BYTES"
( cd "$WORK_DIR/bundle" && tar -cf - --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner . ) \
  | zstd -19 -T0 -q -o "$OUT_DIR/$BUNDLE_NAME.part"
mv -f "$OUT_DIR/$BUNDLE_NAME.part" "$OUT_DIR/$BUNDLE_NAME"
BUNDLE_BYTES="$(stat -c %s "$OUT_DIR/$BUNDLE_NAME")"
BUNDLE_SHA="$(sha256sum "$OUT_DIR/$BUNDLE_NAME" | cut -d' ' -f1)"

# 边车摘要（安装器的摘要闸门取它；发布时一并上传）
printf '%s  %s\n' "$BUNDLE_SHA" "$BUNDLE_NAME" >"$OUT_DIR/$BUNDLE_NAME.sha256"

if [ "$DO_PIN" -eq 1 ]; then
  printf '%s\n' "$BUNDLE_SHA" >"$PIN_FILE"
  say "✓ 已回填发布 pin：$PIN_FILE（= install.sh 的 BUNDLE_PIN_SHA256 取值）"
fi

say ""
say "✅ bundle 构建完成"
say "   产物：$OUT_DIR/$BUNDLE_NAME（$(numfmt --to=iec "$BUNDLE_BYTES" 2>/dev/null || printf '%s B' "$BUNDLE_BYTES")）"
say "   sha256：$BUNDLE_SHA"
say "   明细：dist=$(du -sh "$WORK_DIR/bundle/dist" | cut -f1) · uv-cache=$(du -sh "$WORK_DIR/bundle/uv-cache" | cut -f1) · 解压后 tools=$(du -sh "$WORK_DIR/py-${PY_VERSION}" | cut -f1)+$(du -sh "$WORK_DIR/uv-${UV_VERSION}" | cut -f1)"
say "   自检：bash scripts/install.sh bundle --bundle '$OUT_DIR/$BUNDLE_NAME'"
