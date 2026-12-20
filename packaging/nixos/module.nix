{ config, lib, pkgs, ... }:

let
  cfg = config.services.omnibookFanCurves;
  driver = config.boot.kernelPackages.callPackage ./driver.nix { };
  package = pkgs.callPackage ./package.nix { inherit driver; inherit (cfg) plasmaWidget; };
  app = "${package}/libexec/omnibook-fan-curves";
  batteryApplet = pkgs.callPackage ./battery-applet.nix { inherit package; };

  # Shared sandbox for the root services. ProtectSystem=strict leaves only
  # StateDirectory/RuntimeDirectory and explicit ReadWritePaths writable.
  hardening = {
    NoNewPrivileges = true;
    ProtectSystem = "strict";
    ProtectHome = true;
    PrivateTmp = true;
    PrivateDevices = true;
    PrivateNetwork = true;
    PrivateIPC = true;
    ProtectHostname = true;
    ProtectClock = true;
    ProtectKernelTunables = true;
    ProtectKernelLogs = true;
    ProtectControlGroups = true;
    ProtectProc = "invisible";
    ReadOnlyPaths = [ "/sys" ];
    LockPersonality = true;
    RestrictNamespaces = true;
    RestrictRealtime = true;
    RestrictSUIDSGID = true;
    RestrictAddressFamilies = "AF_UNIX";
    SystemCallArchitectures = "native";
    SystemCallErrorNumber = "EPERM";
  };

  # Short-lived oneshot loaders: the only units holding CAP_SYS_MODULE. They
  # run before the daemons so /sys/module/<driver>/parameters already exists
  # when systemd resolves the daemons' ReadWritePaths= at namespace setup.
  # Not RemainAfterExit: a daemon (auto-)restart re-runs the idempotent loader.
  loaderConfig = command: hardening // {
    Type = "oneshot";
    ExecStart = command;
    TimeoutStartSec = 30;
    CapabilityBoundingSet = "CAP_SYS_MODULE";
    MemoryDenyWriteExecute = true;
    SystemCallFilter = [ "@system-service" "@module" ];
  };

  # Long-running daemons: no capabilities and no module loading at all.
  daemonConfig = hardening // {
    CapabilityBoundingSet = "";
    ProtectKernelModules = true;
    SystemCallFilter = [ "@system-service" ];
  };
in {
  options.services.omnibookFanCurves = {
    enable = lib.mkEnableOption "HP OmniBook 8DA8 fan curves";
    plasmaWidget = lib.mkEnableOption "the optional Plasma 6 fan control widget";
    batteryLimit.enable = lib.mkEnableOption "the optional battery charge-limit service";
    allowUntestedBios = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Deprecated compatibility option. Firmware compatibility is checked automatically.";
    };
    batteryApplet = lib.mkOption {
      type = lib.types.package;
      readOnly = true;
      default = batteryApplet;
      description = "KDE battery applet with the HP thermal controls, built against the system powerdevil. Requires plasmaWidget.";
    };
    controlUsers = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Local users allowed to change fan and battery settings without a prompt.";
    };
  };

  config = lib.mkIf cfg.enable {
    users.groups.omnibook-control.members = cfg.controlUsers;
    environment.systemPackages = [ package ] ++ lib.optional cfg.plasmaWidget pkgs.kdePackages.plasma5support;

    systemd.sockets.omnibook-control = {
      description = "HP OmniBook control socket";
      wantedBy = [ "sockets.target" ];
      socketConfig = {
        ListenStream = "/run/omnibook-control.sock";
        SocketMode = "0660";
        SocketGroup = "omnibook-control";
        Backlog = 32;
        TriggerLimitIntervalSec = 0;
        RemoveOnStop = true;
      };
    };

    systemd.services.omnibook-control = {
      bindsTo = [ "omnibook-control.socket" ];
      after = [ "omnibook-control.socket" "omnibook-fan-curves.service" ]
        ++ lib.optional cfg.batteryLimit.enable "omnibook-charge-limit.service";
      description = "HP OmniBook privileged control listener";
      serviceConfig = {
        ExecStart = "${app}/curve-python ${app}/control_runner.py listen";
        StandardOutput = "journal";
        StandardError = "journal";
        Restart = "on-failure";
        RestartSec = 1;
        TasksMax = 24;
        NoNewPrivileges = true;
        CapabilityBoundingSet = "";
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectKernelModules = true;
        RestrictAddressFamilies = "AF_UNIX";
        ReadOnlyPaths = [ "/sys" ];
        ReadWritePaths = [
          "-/var/lib/omnibook-fan-curves"
          "-/run/omnibook-fan-curves"
          "-/var/lib/omnibook-charge-limit"
          "-/sys/devices/platform/hp-wmi/platform-profile"
          "-/sys/module/omnibook_charge_control/parameters/native_limit"
          # No /etc/X11/xorg.conf.d: /etc is declarative on NixOS (X11 users set
          # VariableRefresh in services.xserver.deviceSection) and KDE Wayland
          # applies Adaptive Sync per user through kscreen-doctor.
        ];
      };
    };

    systemd.services.omnibook-fan-driver = {
      description = "HP OmniBook fan control driver loader";
      after = [ "systemd-modules-load.service" ];
      before = [ "omnibook-fan-curves.service" ];
      unitConfig.ConditionArchitecture = "x86-64";
      serviceConfig = loaderConfig "${app}/curve-python ${app}/curve_control.py load-driver";
    };

    systemd.services.omnibook-fan-curves = {
      description = "HP OmniBook custom fan curves";
      wants = [ "omnibook-fan-driver.service" ];
      after = [ "systemd-modules-load.service" "omnibook-fan-driver.service" ];
      wantedBy = [ "multi-user.target" ];
      unitConfig.ConditionArchitecture = "x86-64";
      # PowerModeSync calls powerprofilesctl (system D-Bus) when available.
      path = lib.optional config.services.power-profiles-daemon.enable
        config.services.power-profiles-daemon.package;
      serviceConfig = daemonConfig // {
        ExecStart = "${app}/curve-python ${app}/curve_control.py run";
        StateDirectory = "omnibook-fan-curves";
        StateDirectoryMode = "0755";
        RuntimeDirectory = "omnibook-fan-curves";
        RuntimeDirectoryMode = "0755";
        RuntimeDirectoryPreserve = "yes";
        Restart = "on-failure";
        RestartSec = 3;
        TimeoutStopSec = 10;
        ReadWritePaths = [
          "-/sys/module/omnibook_fan_probe/parameters"
          "-/sys/devices/platform/hp-wmi/platform-profile"
        ];
      };
    };

    systemd.services.omnibook-charge-driver = lib.mkIf cfg.batteryLimit.enable {
      description = "HP OmniBook battery charge-control driver loader";
      after = [ "systemd-modules-load.service" ];
      before = [ "omnibook-charge-limit.service" ];
      unitConfig.ConditionPathExistsGlob = "/sys/class/power_supply/BAT*";
      serviceConfig = loaderConfig "${app}/curve-python ${app}/battery_limit.py load-driver";
    };

    systemd.services.omnibook-charge-limit = lib.mkIf cfg.batteryLimit.enable {
      description = "HP OmniBook battery charge limit";
      wants = [ "omnibook-charge-driver.service" ];
      after = [ "systemd-modules-load.service" "omnibook-charge-driver.service" ];
      wantedBy = [ "multi-user.target" ];
      unitConfig.ConditionPathExistsGlob = "/sys/class/power_supply/BAT*";
      serviceConfig = daemonConfig // {
        ExecStart = "${app}/curve-python ${app}/battery_limit.py run";
        StateDirectory = "omnibook-charge-limit";
        RuntimeDirectory = "omnibook-charge-limit";
        StateDirectoryMode = "0755";
        RuntimeDirectoryMode = "0755";
        Restart = "on-failure";
        RestartSec = 3;
        TimeoutStopSec = 30;
        MemoryDenyWriteExecute = true;
        ReadWritePaths = [ "-/sys/module/omnibook_charge_control/parameters" ];
      };
    };
  };
}
