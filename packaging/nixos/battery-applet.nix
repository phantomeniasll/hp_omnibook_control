# KDE's battery applet rebuilt with the HP thermal controls in its popup.
# Built from the same powerdevil the system uses, so it always matches.
{ kdePackages, package }:

kdePackages.powerdevil.overrideAttrs (old: {
  pname = "powerdevil-hp-battery-applet";
  outputs = [ "out" ];
  separateDebugInfo = false;
  doInstallCheck = false;

  postPatch = (old.postPatch or "") + ''
    applet=applets/batterymonitor
    cp ${package}/share/plasma/plasmoids/local.omnibook.thermal/contents/ui/HpThermalControls.qml \
      "$applet/HpThermalControls.qml"
    substituteInPlace "$applet/CMakeLists.txt" \
      --replace-fail '        PopupDialog.qml' $'        HpThermalControls.qml\n        PopupDialog.qml'
    patch "$applet/PopupDialog.qml" < ${./battery-controls.patch}
  '';

  buildPhase = ''
    runHook preBuild
    cmake --build . --target org.kde.plasma.battery --parallel $NIX_BUILD_CORES
    runHook postBuild
  '';

  installPhase = ''
    runHook preInstall
    find . -name org.kde.plasma.battery.so -print -quit |
      xargs -r -I '{}' install -Dm755 '{}' "$out/lib/qt-6/plugins/plasma/applets/org.kde.plasma.battery.so"
    test -f "$out/lib/qt-6/plugins/plasma/applets/org.kde.plasma.battery.so"
    runHook postInstall
  '';

  passthru = (old.passthru or { }) // { base = kdePackages.powerdevil; };
})
