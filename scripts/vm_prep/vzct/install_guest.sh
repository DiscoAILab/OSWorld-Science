#!/usr/bin/env bash
# In-guest installer of the ubuntu_vzct snapshot, run through OSWorld-Science common/guest_run.py by vzct_setup.py as
# the agent's account; it re-runs itself as root for the system part, then applies the desktop settings as the agent.
#
# Inputs, uploaded by vzct_setup.py to /tmp/vzct-prov (mode 0700):
#   install.env        the pins (pins.sh) as `export K="V"` lines, plus VZCT_RESOLVED_COMMIT
#   vzct-src.tar.gz    `git archive` of the pinned vzct-bench commit (vzctsim/, pyproject.toml, README.md, the files
#                      of deploy/osworld/runner/scripts/vm_prep/vzct/)
#   tasks.json         the private {task_id: {seed, layout_seed, ...}} map (absent with --no-tasks); never printed
#
# Result:
#   /opt/vzct-python                 CPython (python-build-standalone, sha256-checked), root 0755
#   /opt/vzct-bench/{src,venv}       service side: numpy + scipy + vzctsim; root:ctsim 0750 (the agent cannot read it)
#   /opt/vzct-console/venv           agent side: vzctsim (client, console, recon CLI), PySide6, SimpleITK, pynrrd, RTK
#   /usr/local/bin/{vzct-console,vzct-recon,vzct-start}, /usr/local/sbin/{vzct-lockdown,vzct-bench-reset}
#   account ctsim (system, no login), /var/lib/ctsim/{private 0700, public 0755}, private/tasks.json 0600
#   /etc/systemd/system/vzct.service (enabled, running: socket /run/ctsim/ctsim.sock, no episode yet)
#   /usr/share/applications/vzct-console.desktop
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
P=/tmp/vzct-prov
PW=${SUDO_PASSWORD:-password}

if [ "$(id -u)" -ne 0 ]; then
    # ---------------------------------------------------------------- as the agent: root part, then desktop settings
    echo "$PW" | sudo -S -p '' -E bash "$0" "$@"
    uid=$(id -u)
    if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "/run/user/$uid/bus" ]; then
        export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$uid}" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus"
    fi
    gsettings set org.gnome.desktop.notifications show-banners false || true
    gsettings set org.gnome.desktop.session idle-delay 0 || true
    gsettings set org.gnome.desktop.screensaver lock-enabled false || true
    echo "install_guest: done"
    exit 0
fi

# -------------------------------------------------------------------- as root
trap 'shred -u -z "$P/tasks.json" 2>/dev/null || true; rm -rf "$P/src" "$P/py.tgz"' EXIT
# shellcheck disable=SC1091
. "$P/install.env"
: "${PY_URL:?}" "${PY_SHA256:?}" "${AGENT_USER:?}" "${SVC_USER:?}" "${VZCT_RESOLVED_COMMIT:?}"

echo "--- apt: curl, Qt's xcb runtime, wmctrl ---"
ok=0
for _ in $(seq 1 30); do
    if apt-get -o DPkg::Lock::Timeout=180 update -qq && apt-get -o DPkg::Lock::Timeout=180 install -y -qq \
        --no-install-recommends curl ca-certificates wmctrl libegl1 libgl1 libglib2.0-0 libfontconfig1 libdbus-1-3 \
        libxkbcommon0 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 \
        libxcb-render-util0 libxcb-shape0 libxcb-xinerama0 libxcb-xkb1 libxcb-xfixes0 libxrender1 libxi6; then
        ok=1; break
    fi
    echo "  waiting for the package manager"; sleep 5
done
[ "$ok" = 1 ]

echo "--- python ${PY_VERSION} (python-build-standalone ${PY_RELEASE}) ---"
curl -sSfL --retry 5 -o "$P/py.tgz" "$PY_URL"
echo "$PY_SHA256  $P/py.tgz" | sha256sum -c -
rm -rf "/opt/vzct-python-${PY_VERSION}"
mkdir -p "/opt/vzct-python-${PY_VERSION}"
tar -xzf "$P/py.tgz" -C "/opt/vzct-python-${PY_VERSION}" --strip-components=1
ln -sfn "/opt/vzct-python-${PY_VERSION}" /opt/vzct-python
chown -R root:root "/opt/vzct-python-${PY_VERSION}"; chmod -R go-w,a+rX "/opt/vzct-python-${PY_VERSION}"
PY=/opt/vzct-python/bin/python3
"$PY" --version

echo "--- service account ${SVC_USER} ---"
getent group "$SVC_USER" >/dev/null || groupadd --system "$SVC_USER"
getent passwd "$SVC_USER" >/dev/null || useradd --system --gid "$SVC_USER" --home-dir /var/lib/ctsim --no-create-home \
    --shell /usr/sbin/nologin "$SVC_USER"
passwd -l "$SVC_USER" >/dev/null 2>&1 || true

echo "--- vzct-bench ${VZCT_RESOLVED_COMMIT:0:12} ---"
systemctl stop vzct.service 2>/dev/null || true
rm -rf "$P/src" /opt/vzct-bench /opt/vzct-console
mkdir -p "$P/src" /opt/vzct-bench /opt/vzct-console
tar -xzf "$P/vzct-src.tar.gz" -C "$P/src"
cp -a "$P/src" /opt/vzct-bench/src
echo "$VZCT_RESOLVED_COMMIT" > /opt/vzct-bench/COMMIT
G="$P/src/deploy/osworld/runner/scripts/vm_prep/vzct"
# shellcheck disable=SC2086
pipq() { "$1/bin/python" -m pip install -q --disable-pip-version-check --no-cache-dir "${@:2}"; }

"$PY" -m venv /opt/vzct-bench/venv
pipq /opt/vzct-bench/venv $NUMPY_PIN $SCIPY_PIN
pipq /opt/vzct-bench/venv --no-deps /opt/vzct-bench/src
"$PY" -m venv /opt/vzct-console/venv
# shellcheck disable=SC2086
pipq /opt/vzct-console/venv $NUMPY_PIN $SCIPY_PIN $SITK_PIN $PYNRRD_PIN $PYSIDE_PIN $RTK_PIN
pipq /opt/vzct-console/venv --no-deps /opt/vzct-bench/src
# Strip server/simulator modules and compile internal console modules to bytecode so agents cannot read source
for m in physics phantom service ledger; do
    rm -f /opt/vzct-console/venv/lib/python*/site-packages/vzctsim/"$m".py \
          /opt/vzct-console/venv/lib/python*/site-packages/vzctsim/__pycache__/"$m".*.pyc
done
/opt/vzct-console/venv/bin/python -OO -m compileall -q -b /opt/vzct-console/venv/lib/python*/site-packages/vzctsim/
for f in /opt/vzct-console/venv/lib/python*/site-packages/vzctsim/*.py; do
    case "$(basename "$f")" in
        __init__.py|client.py) ;;
        *) rm -f "$f" ;;
    esac
done
/opt/vzct-console/venv/bin/python -c "import vzctsim.console_gui, vzctsim.recon_cli, PySide6, SimpleITK, nrrd; from vzctsim.recon import rtk_available; print('console venv ok, rtk', rtk_available())"
/opt/vzct-bench/venv/bin/python -c "import vzctsim.service; print('service venv ok')"
chown -R root:root /opt/vzct-console; chmod -R go-w,a+rX /opt/vzct-console
chown -R root:"$SVC_USER" /opt/vzct-bench; chmod -R g-w,o-rwx /opt/vzct-bench; chmod -R g+rX /opt/vzct-bench

echo "--- commands ---"
install -o root -g root -m 0755 "$G/vzct-console" /usr/local/bin/vzct-console
install -o root -g root -m 0755 "$G/vzct-recon" /usr/local/bin/vzct-recon
install -o root -g root -m 0755 "$G/vzct-start" /usr/local/bin/vzct-start
install -o root -g root -m 0750 "$G/vzct-lockdown" /usr/local/sbin/vzct-lockdown
install -o root -g root -m 0750 "$G/vzct-bench-reset" /usr/local/sbin/vzct-bench-reset
cat > /usr/share/applications/vzct-console.desktop <<'EOF'
[Desktop Entry]
Type=Application
Name=VZCT Scan Console
Comment=Variable-zoom cone-beam CT scanner console
Exec=/usr/local/bin/vzct-console --url unix:///run/ctsim/ctsim.sock --public-dir /var/lib/ctsim/public
Terminal=false
Categories=Science;Education;
StartupWMClass=vzct-console
EOF
chmod 0644 /usr/share/applications/vzct-console.desktop
update-desktop-database /usr/share/applications 2>/dev/null || true
cat > /etc/xdg/autostart/vzct-xhost.desktop <<'EOF'
[Desktop Entry]
Type=Application
Name=VZCT Xhost Grant
Exec=/bin/sh -c 'xhost +SI:localuser:ctsim >/dev/null 2>&1 || true'
OnlyShowIn=GNOME;XFCE;
X-GNOME-Autostart-enabled=true
EOF
chmod 0644 /etc/xdg/autostart/vzct-xhost.desktop
if [ -f /usr/share/defaults/at-spi2/accessibility.conf ]; then
    mkdir -p /etc/at-spi2
    sed "s|<allow user=\"root\"/>|<allow user=\"root\"/>\n    <allow user=\"${SVC_USER}\"/>|" \
        /usr/share/defaults/at-spi2/accessibility.conf > /etc/at-spi2/accessibility.conf
    chmod 0644 /etc/at-spi2/accessibility.conf
fi
# Race-free AT-SPI bus mount: bind /run/user/1000/at-spi -> /run/vzct-atspi so ctsim
# connects directly to bus_0 (preserving SO_PEERCRED) even when GLib resets /run/user/1000 to 0700.
echo "d /run/vzct-atspi 0755 root root -" > /etc/tmpfiles.d/vzct-atspi.conf
chmod 0644 /etc/tmpfiles.d/vzct-atspi.conf
systemd-tmpfiles --create /etc/tmpfiles.d/vzct-atspi.conf || install -d -m 0755 /run/vzct-atspi
cat > /etc/systemd/system/vzct-atspi-bind.service <<'EOF'
[Unit]
Description=Bind-mount user AT-SPI directory to /run/vzct-atspi for ctsim

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'mkdir -p /run/vzct-atspi && chmod 0755 /run/vzct-atspi && chmod o+x /run/user/1000/at-spi 2>/dev/null || true; mountpoint -q /run/vzct-atspi || mount --bind /run/user/1000/at-spi /run/vzct-atspi'
ExecStop=/bin/sh -c 'mountpoint -q /run/vzct-atspi && umount /run/vzct-atspi || true'
EOF
cat > /etc/systemd/system/vzct-atspi-bind.path <<'EOF'
[Unit]
Description=Watch for user AT-SPI bus_0 and bind-mount to /run/vzct-atspi

[Path]
PathExists=/run/user/1000/at-spi/bus_0
Unit=vzct-atspi-bind.service

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 /etc/systemd/system/vzct-atspi-bind.service /etc/systemd/system/vzct-atspi-bind.path
systemctl enable vzct-atspi-bind.path || true

echo "--- state directories ---"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0755 /var/lib/ctsim
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0700 /var/lib/ctsim/private
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0755 /var/lib/ctsim/public
if [ -s "$P/tasks.json" ]; then
    install -o "$SVC_USER" -g "$SVC_USER" -m 0600 "$P/tasks.json" /var/lib/ctsim/private/tasks.json
    echo "  private task list installed (not printed)"
else
    echo "  no task list baked (--no-tasks): /start_task refuses every id until one is installed"
fi

echo "--- service ---"
install -o root -g root -m 0644 "$G/vzct.service" /etc/systemd/system/vzct.service
systemctl daemon-reload
systemctl enable vzct.service
/usr/local/sbin/vzct-bench-reset
systemctl is-active vzct.service
echo "install_guest: root part done (${VZCT_RESOLVED_COMMIT:0:12})"
