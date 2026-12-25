#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────
# Download the MCPQ plugin jar into the mounted plugins dir.
# Run once before `docker compose up`.
#
#   chmod +x scripts/download-plugins.sh
#   ./scripts/download-plugins.sh
#
# See: https://github.com/mcpq/mcpq-plugin/releases
# ──────────────────────────────────────────────────────────
set -euo pipefail

MCPQ_VERSION="${MCPQ_VERSION:-2.2}"
MCPQ_SHA256="${MCPQ_SHA256:-65a8ea905afe7116c9b9fbdb826d005c7bfb6dbe843e1e2026c5e79289f341bc}"
PLUGINS_DIR="${PLUGINS_DIR:-./mcpq-plugins}"
MCPQ_JAR_URL="https://github.com/mcpq/mcpq-plugin/releases/download/v${MCPQ_VERSION}/mcpq-${MCPQ_VERSION}.jar"

mkdir -p "$PLUGINS_DIR"

# ── MCPQ ──
if [ -f "${PLUGINS_DIR}/mcpq-${MCPQ_VERSION}.jar" ]; then
    echo "✓ MCPQ ${MCPQ_VERSION} already downloaded; verifying checksum."
else
    echo "↓ Downloading MCPQ ${MCPQ_VERSION} from GitHub releases..."
    if command -v curl &>/dev/null; then
        curl -fsSL "$MCPQ_JAR_URL" -o "${PLUGINS_DIR}/mcpq-${MCPQ_VERSION}.jar"
    elif command -v wget &>/dev/null; then
        wget -q "$MCPQ_JAR_URL" -O "${PLUGINS_DIR}/mcpq-${MCPQ_VERSION}.jar"
    else
        echo "✗ Need curl or wget." >&2
        exit 1
    fi
fi
printf '%s  %s\n' "$MCPQ_SHA256" "${PLUGINS_DIR}/mcpq-${MCPQ_VERSION}.jar" | sha256sum -c -
echo "✓ Saved mcpq-${MCPQ_VERSION}.jar"

# ── ViaVersion + ViaBackwards (optional) ──
# Only the Mineflayer backend needs them: its client speaks Minecraft 26.1.
if [ "${WITH_VIA:-0}" = "1" ]; then
    VIA_VERSION="5.12.2"
    while read -r name sha256; do
        jar="${PLUGINS_DIR}/${name}-${VIA_VERSION}.jar"
        if [ ! -f "$jar" ]; then
            echo "↓ Downloading ${name} ${VIA_VERSION}..."
            curl -fsSL -o "$jar" \
                "https://github.com/ViaVersion/${name}/releases/download/${VIA_VERSION}/${name}-${VIA_VERSION}.jar"
        fi
        printf '%s  %s\n' "$sha256" "$jar" | sha256sum -c -
    done <<'JARS'
ViaVersion 24e4876fefe73e08a4c87cd6c457ee0916e62dd69656631caf41e26f909d504b
ViaBackwards 9a148a80ea22074f4bd1626cdbe254a4cd998bf44e7ceaff4e285a1b6b35da42
JARS
fi

# ── Bot plugin (replaces fakeplayer + CommandAPI) ──
# Build from source in bot-plugin/ — requires Java 25+ (the project includes a Gradle wrapper)
BOT_PLUGIN_DIR="${BOT_PLUGIN_DIR:-./bot-plugin}"
BOT_PLUGIN_JAR="${PLUGINS_DIR}/mc-bot-plugin-1.0.0.jar"
if [ ! -x "${BOT_PLUGIN_DIR}/gradlew" ]; then
    echo "✗ Bot plugin Gradle wrapper not found at ${BOT_PLUGIN_DIR}/gradlew." >&2
    exit 1
fi
echo "↓ Building bot plugin against pinned Paper 26.2 build 123..."
(cd "$BOT_PLUGIN_DIR" && ./gradlew clean build --no-daemon)
cp "${BOT_PLUGIN_DIR}/build/libs/mc-bot-plugin-1.0.0.jar" "$BOT_PLUGIN_JAR"
echo "✓ Saved $(basename "$BOT_PLUGIN_JAR")"
