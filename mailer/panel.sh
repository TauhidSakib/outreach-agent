#!/bin/bash
# Start / stop the control panel as a macOS background service. usage: panel.sh start|stop|restart|status
HERE="$(cd "$(dirname "$0")" && pwd)"; L=app.outreach.agent.panel; P=~/Library/LaunchAgents/$L.plist
PY="$(command -v python3)"
case "$1" in
  start)   mkdir -p "$HERE/logs"; cat > "$P" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$L</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$HERE/app.py</string></array>
  <key>WorkingDirectory</key><string>$HERE</string>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HERE/logs/panel.log</string>
  <key>StandardErrorPath</key><string>$HERE/logs/panel.err</string>
</dict></plist>
EOF
           launchctl bootstrap gui/$(id -u) "$P" 2>/dev/null || launchctl kickstart -k gui/$(id -u)/$L; sleep 2; open http://127.0.0.1:8765 ;;
  stop)    launchctl bootout gui/$(id -u)/$L ;;
  restart) launchctl kickstart -k gui/$(id -u)/$L ;;
  *)       launchctl print gui/$(id -u)/$L 2>/dev/null | grep -E "state|pid" || echo "not running" ;;
esac
