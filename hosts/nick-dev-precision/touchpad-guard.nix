# Block the touchpad until N seconds after typing stops.
# Control with `touchpad-guard status|on|off|toggle|timeout SECS|logs` (no sudo).
{ pkgs, ... }:

let
  daemon = ./files/touchpad-guard/touchpad-guardd.py;
  cli = pkgs.writeShellScriptBin "touchpad-guard"
    (builtins.readFile ./files/touchpad-guard/touchpad-guard);
in
{
  environment.systemPackages = [ cli ];

  # Settings dir/file writable by wheel so the CLI needs no sudo.
  # `f` only creates the file if missing, so your settings survive rebuilds.
  systemd.tmpfiles.rules = [
    "d /var/lib/touchpad-guard 2775 root wheel -"
    "f /var/lib/touchpad-guard/config 0664 root wheel - ENABLED=1\\nTIMEOUT=1.0\\nTOUCHPAD_MATCH=Touchpad\\n"
  ];

  systemd.services.touchpad-guard = {
    description = "Disable touchpad until N seconds after typing";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-udev-settle.service" "systemd-tmpfiles-setup.service" ];
    serviceConfig = {
      ExecStart = "${pkgs.python3}/bin/python3 -u ${daemon}";
      # Failsafe: never leave the touchpad inhibited if the daemon dies.
      ExecStopPost = pkgs.writeShellScript "touchpad-guard-uninhibit" ''
        for f in /sys/class/input/input*/inhibited; do
          d=$(dirname "$f")
          case "$(cat "$d/name" 2>/dev/null)" in
            *27C6*|*Touchpad*|*TouchPad*) echo 0 > "$f" || true ;;
          esac
        done
      '';
      Restart = "always";
      RestartSec = 2;
      # Hardening: it only needs to read /dev/input and the config file.
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateNetwork = true;
      NoNewPrivileges = true;
      ReadOnlyPaths = [ "/var/lib/touchpad-guard" ];
      DeviceAllow = [ "char-input r" ];
      DevicePolicy = "closed";
    };
  };
}
