#!/bin/bash
# Start the pinned image's real XFCE panel without a GPU or a wallet volume.
set -euo pipefail

if [[ $# == 0 ]]; then
    cd "$(dirname "$0")/.."
    image=$(awk '$1 == "AXGT_HOST_SESSION_CONTAINER_IMAGE:" {print $2}' docker-compose.yml)
    [[ $image =~ ^sha256:[a-f0-9]{64}$ ]]
    for scenario in fresh returning ssh; do
        PANEL_IMAGE="$image" docker compose --env-file /dev/null -p "panel-check-$$" -f - \
            run --rm --no-deps -T --interactive=false desktop /panel-test.sh "$scenario" <<'YAML'
services:
  desktop:
    image: ${PANEL_IMAGE:?}
    pull_policy: never
    entrypoint: ["/bin/bash"]
    network_mode: none
    read_only: true
    security_opt: ["no-new-privileges:true"]
    init: true
    tmpfs:
      - /home/aXonian:rw,size=64M,mode=0755
      - /tmp:rw,size=64M,mode=1777
      - /run:rw,size=16M,mode=0755
    volumes:
      - ./scripts/test_desktop_panel.sh:/panel-test.sh:ro
YAML
    done
    exit 0
fi

# All fixtures below belong to the disposable container.
[[ $0 == /panel-test.sh && $(stat -f -c %T /home/aXonian) == tmpfs ]]
export HOME=/home/aXonian
cd "$HOME"
chown aXonian:aXonian .
channels=.config/xfce4/xfconf/xfce-perchannel-xml
prepare() {
    /usr/bin/python3 -IS /usr/local/bin/prepare_session_config.py "$1"
}
case "$1" in
    fresh) ;;
    returning)
        # Reproduce a correctly owned home with root-owned intermediate paths.
        mkdir -p .config/axonos/ssh .config/xfce4/panel/launcher-{7,9}
        chmod 700 .config/axonos/ssh
        install -d -o aXonian -g aXonian "$channels"
        ;;
    ssh)
        AXONOS_SELECTED_TEMPLATE=python prepare ""
        [[ $(cat .config/axonos/selected_template) == python && ! -e .config/xfce4 ]]
        echo "PASS headless session"
        exit 0
        ;;
    *) exit 2 ;;
esac

seed=/etc/axonos/xfce4/xfce4-desktop.xml
prepare "$seed"
cmp "$seed" "$channels/xfce4-desktop.xml"
for path in .config .config/xfce4 .config/xfce4/panel .config/xfce4/xfconf "$channels"; do
    runuser -u aXonian -- test -w "$path"
done
if [[ $1 == returning ]]; then
    [[ $(stat -c %u:%a .config/axonos/ssh) == 0:700 ]]
fi

install -d -m 1777 /tmp/.X11-unix /tmp/.ICE-unix
timeout 25 runuser -u aXonian -- xvfb-run -a -s '-screen 0 1920x1080x24 -nolisten tcp' \
    dbus-run-session -- bash -eu <<'PANEL'
xfwm4 --compositor=off &
xfce4-panel &
pid=$!
for i in {1..80}; do
    kill -0 "$pid"
    window=$(xwininfo -root -tree | awk '/Xfce4-panel/ && /960x5[67]/ && /\+480\+102[34]/ {print $1;exit}')
    [[ -z $window ]] || break
    sleep 0.1
done
[[ -n $window ]]
xfconf-query -c xfce4-panel -p /plugins/plugin-5/tooltip-format -s 'Custom clock'
sleep 3
xwininfo -id "$window" | grep -q 'Map State: IsViewable'
xfce4-panel --quit
PANEL

sha256sum "$channels/xfce4-panel.xml" .config/xfce4/panel/launcher-{7,9}/*.desktop > /tmp/panel.files
grep -q 'Custom clock' "$channels/xfce4-panel.xml"
prepare "$seed"
sha256sum -c /tmp/panel.files
echo "PASS $1 desktop"
