{ config, lib, pkgs, ... }:

let
  cfg = config.services.follow-me;

  # HailoRT 5.3.0's published wheel is CPython 3.13 / x86_64. Keep the
  # ordinary webcam install on the host's default Python unless Hailo is enabled.
  python = if (cfg.hailo.enable || cfg.opencvAcceleration == "cuda")
    then pkgs.python313
    else pkgs.python3;
  pythonPackages = python.pkgs;

  appIndicator =
    if pkgs ? libayatana-appindicator then pkgs.libayatana-appindicator
    else if pkgs ? libappindicator-gtk3 then pkgs.libappindicator-gtk3
    else null;

  hailortPython = pythonPackages.buildPythonPackage {
    pname = "hailort";
    version = "5.3.0";
    format = "wheel";
    src = cfg.hailo.pythonWheel;
    nativeBuildInputs = [ pkgs.dpkg pkgs.patchelf ];
    buildInputs = [ pkgs.libusb1 pkgs.stdenv.cc.cc.lib ];
    propagatedBuildInputs = [ pythonPackages.numpy pkgs.libusb1 ];
    # The upstream wheel metadata does not reliably identify the Python module
    # path, so tell Nix which interpreter owns this binding.
    passthru.pythonModule = python;
    doCheck = false;
    pythonImportsCheck = [ "hailo_platform" ];
    postInstall = ''
      payload="$TMPDIR/hailort-runtime"
      mkdir -p "$payload" "$out/lib"
      ${pkgs.dpkg}/bin/dpkg-deb -x ${cfg.hailo.runtimeDeb} "$payload"
      find "$payload" -name 'libhailort.so*' \( -type f -o -type l \) \
        -exec cp -a -t "$out/lib" {} +
      extension="$out/${python.sitePackages}/hailo_platform/pyhailort/_pyhailort.cpython-313-x86_64-linux-gnu.so"
      ${pkgs.patchelf}/bin/patchelf --set-rpath "$out/lib:${pkgs.stdenv.cc.cc.lib}/lib:${pkgs.libusb1}/lib" "$extension"
      for library in "$out"/lib/libhailort.so*; do
        [ -L "$library" ] || ${pkgs.patchelf}/bin/patchelf --set-rpath "${pkgs.stdenv.cc.cc.lib}/lib:${pkgs.libusb1}/lib" "$library"
      done
    '';
  };

  opencv =
    if cfg.opencvAcceleration == "cuda" then
      pkgs.cudaPackages.pkgs.python313Packages.opencv4.override {
        enableCuda = true;
        enableCublas = true;
        enableCufft = true;
        enableCudnn = true;
        enableGtk3 = true;
      }
    else
      pythonPackages.opencv4.override { enableGtk3 = true; };

  # The translation file is resolved relative to the running script.
  appSource = pkgs.runCommand "follow-me-source" { } ''
    mkdir -p "$out"
    cp ${../linux_motorized_camera_driver.py} "$out/linux_motorized_camera_driver.py"
    cp ${../camera_driver.lng} "$out/camera_driver.lng"
  '';

  # Local model paths are optional. Keeping their defaults null means the
  # application downloads per-user, rather than copying potentially restricted
  # vendor/model files into the world-readable Nix store.
  pythonEnv = python.withPackages (ps: [
    opencv
    ps.numpy
    ps.pystray
    ps.pillow
    ps.pygobject3
    ps.tkinter
  ] ++ lib.optional cfg.hailo.enable hailortPython);

  hailoUsbDriver = pkgs.stdenv.mkDerivation {
    pname = "hailort-usb-driver";
    version = "5.3.0";
    src = cfg.hailo.usbDriverDeb;
    nativeBuildInputs = [ pkgs.binutils pkgs.gnutar pkgs.zstd pkgs.patchelf ];
    dontUnpack = true;
    dontStrip = true;
    dontPatchELF = true;

    buildPhase = ''
      runHook preBuild
      mkdir payload
      ${pkgs.binutils}/bin/ar p "$src" data.tar.zst \
        | ${pkgs.zstd}/bin/zstd -d \
        | ${pkgs.gnutar}/bin/tar -xf - -C payload
      runHook postBuild
    '';

    installPhase = ''
      runHook preInstall
      install -Dm755 payload/usr/bin/hailo_usb_loader "$out/bin/hailo_usb_loader"
      if ${pkgs.patchelf}/bin/patchelf --print-interpreter "$out/bin/hailo_usb_loader" >/dev/null 2>&1; then
        ${pkgs.patchelf}/bin/patchelf \
          --set-interpreter "$(cat ${pkgs.stdenv.cc}/nix-support/dynamic-linker)" \
          --set-rpath "${lib.makeLibraryPath [ pkgs.libusb1 pkgs.stdenv.cc.cc.lib ]}" \
          "$out/bin/hailo_usb_loader"
      fi

      install -Dm755 payload/lib/firmware/hailo/hailo10h_usb/load_image.sh \
        "$out/lib/firmware/hailo/hailo10h_usb/load_image.sh"
      install -Dm644 payload/lib/udev/rules.d/51-hailo-usb-udev.rules \
        "$out/lib/udev/rules.d/51-hailo-usb-udev.rules"
      install -Dm644 payload/lib/firmware/hailo/hailo10h_usb/core-image-hailo-hailo10-usb-dongle.ext4 \
        "$out/lib/firmware/hailo/hailo10h_usb/core-image-hailo-hailo10-usb-dongle.ext4"
      install -Dm644 payload/lib/firmware/hailo/hailo10h_usb/core-image-hailo-hailo10-usb-dongle-swu.ext4 \
        "$out/lib/firmware/hailo/hailo10h_usb/core-image-hailo-hailo10-usb-dongle-swu.ext4"
      install -Dm644 payload/lib/firmware/hailo/hailo10h_usb/hailo-update-image-hailo10-usb-dongle.swu \
        "$out/lib/firmware/hailo/hailo10h_usb/hailo-update-image-hailo10-usb-dongle.swu"

      substituteInPlace "$out/lib/firmware/hailo/hailo10h_usb/load_image.sh" \
        --replace-fail '#!/bin/bash' '#!${pkgs.bash}/bin/bash' \
        --replace-fail 'set -e' 'set -e\nexport PATH="${lib.makeBinPath [ pkgs.coreutils pkgs.util-linux ]}"' \
        --replace-fail '/usr/bin/hailo_usb_loader' '/run/current-system/sw/bin/hailo_usb_loader'
      substituteInPlace "$out/lib/udev/rules.d/51-hailo-usb-udev.rules" \
        --replace-fail '/usr/bin/systemd-run' '${pkgs.systemd}/bin/systemd-run' \
        --replace-fail '/lib/firmware/hailo/hailo10h_usb/load_image.sh' \
          "$out/lib/firmware/hailo/hailo10h_usb/load_image.sh" \
        --replace-fail 'MODE="0666"' 'MODE="0660", GROUP="${cfg.hailo.usbGroup}"'
      runHook postInstall
    '';
  };

  followMe = pkgs.writeShellApplication {
    name = "follow-me";
    runtimeInputs = [
      pythonEnv
      pkgs.v4l-utils
      pkgs.ffmpeg
      pkgs.curl
      pkgs.gobject-introspection
      pkgs.graphene
      pkgs.gtk3
      pkgs.gtk4
    ] ++ lib.optional (appIndicator != null) appIndicator;
    text = ''
      export FOLLOW_ME_NIX_SYSTEM=1
      export RUSTICL_ENABLE=''${RUSTICL_ENABLE:-radeonsi}
      ${lib.optionalString (cfg.models.face != null) "export FOLLOW_ME_FACE_MODEL=${lib.escapeShellArg (toString cfg.models.face)}"}
      ${lib.optionalString (cfg.models.hailoObject != null) "export FOLLOW_ME_OBJECT_MODEL=${lib.escapeShellArg (toString cfg.models.hailoObject)}"}
      ${lib.optionalString (cfg.models.nvidiaObject != null) "export FOLLOW_ME_NVIDIA_OBJECT_MODEL=${lib.escapeShellArg (toString cfg.models.nvidiaObject)}"}
      export GI_TYPELIB_PATH="${pkgs.lib.makeSearchPath "lib/girepository-1.0" (map pkgs.lib.getLib ([
        pkgs.gtk3 pkgs.gtk4 pkgs.graphene pkgs.cairo pkgs.glib pkgs.pango
        pkgs.gdk-pixbuf pkgs.atk pkgs.harfbuzz pkgs.gobject-introspection
        pkgs.gi-docgen
      ] ++ lib.optional (appIndicator != null) appIndicator))}''${GI_TYPELIB_PATH:+:$GI_TYPELIB_PATH}"
      export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath (map pkgs.lib.getLib ([
        pkgs.gtk3 pkgs.gtk4 pkgs.glib pkgs.pango pkgs.gdk-pixbuf pkgs.atk
        pkgs.harfbuzz
      ] ++ lib.optional (appIndicator != null) appIndicator))}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
      exec ${pythonEnv}/bin/python ${appSource}/linux_motorized_camera_driver.py "$@"
    '';
  };
in
{
  options.services.follow-me = {
    enable = lib.mkEnableOption "the Follow Me PTZ webcam and object-tracking application";

    videoUsers = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "alice" ];
      description = "Existing login users that need access to V4L2 video devices.";
    };

    virtualVideo.enable = lib.mkEnableOption "a v4l2loopback output for sharing the webcam stream";

    virtualVideo.deviceNumber = lib.mkOption {
      type = lib.types.ints.between 0 255;
      default = 10;
      description = "The /dev/videoN number assigned to the loopback device.";
    };

    virtualVideo.label = lib.mkOption {
      type = lib.types.str;
      default = "FollowMe";
      description = "Human-readable name advertised for the loopback video device.";
    };

    opencvAcceleration = lib.mkOption {
      type = lib.types.enum [ "cpu" "cuda" ];
      default = "cpu";
      description = ''
        OpenCV build to use for YOLO ONNX inference. CUDA is optional and depends
        on the selected nixpkgs CUDA/OpenCV combination and target GPU support.
        Hailo and AMD OpenCL selection are handled by the application at runtime.
      '';
    };

    models.face = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Optional YuNet model path; otherwise the application downloads it into each user's cache.";
    };

    models.hailoObject = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Optional Hailo-10H YOLOv8n HEF path; otherwise the application downloads it into the user's cache.";
    };

    models.nvidiaObject = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Optional YOLOv8n ONNX path for CUDA/OpenCL/CPU; otherwise the application downloads it into the user's cache.";
    };

    hailo.enable = lib.mkEnableOption "the Hailo-10H USB accelerator runtime";

    hailo.pythonWheel = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Locally obtained HailoRT 5.3.0 CPython 3.13 x86_64 wheel.";
    };

    hailo.runtimeDeb = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Locally obtained HailoRT 5.3.0 AMD64 runtime .deb.";
    };

    hailo.usbDriver.enable = lib.mkEnableOption "the Hailo-10H USB firmware loader and udev rule";

    hailo.usbDriverDeb = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Locally obtained HailoRT 5.3.0 AMD64 USB driver .deb.";
    };

    hailo.usbGroup = lib.mkOption {
      type = lib.types.str;
      default = "video";
      description = "Group permitted by the Hailo USB udev rule (mode 0660).";
    };
  };

  config = lib.mkIf cfg.enable (lib.mkMerge [
    {
      assertions = [
        {
          assertion = !cfg.hailo.usbDriver.enable || cfg.hailo.usbGroup == "video" || builtins.hasAttr cfg.hailo.usbGroup config.users.groups;
          message = "services.follow-me.hailo.usbGroup must name an existing group (normally video).";
        }
        {
          assertion = !cfg.hailo.enable || (cfg.hailo.pythonWheel != null && cfg.hailo.runtimeDeb != null);
          message = "services.follow-me.hailo.enable requires hailo.pythonWheel and hailo.runtimeDeb; obtain these vendor packages from Hailo.";
        }
        {
          assertion = !cfg.hailo.enable || pkgs.stdenv.hostPlatform.isx86_64;
          message = "The bundled HailoRT 5.3.0 wheel/runtime are x86_64 AMD64 only.";
        }
        {
          assertion = !cfg.hailo.usbDriver.enable || cfg.hailo.usbDriverDeb != null;
          message = "services.follow-me.hailo.usbDriver.enable requires hailo.usbDriverDeb.";
        }
        {
          assertion = cfg.opencvAcceleration != "cuda" || pkgs.stdenv.hostPlatform.isx86_64;
          message = "The selected CUDA OpenCV setup is intended for x86_64 Linux hosts.";
        }
      ];

      nixpkgs.config.allowUnfree = lib.mkIf (cfg.opencvAcceleration == "cuda") true;
      environment.systemPackages = [ followMe pythonEnv ];
      environment.sessionVariables = lib.mkIf (cfg.opencvAcceleration == "cuda") {
        OPENCV_OCL4DNN_CONFIG_PATH = "$HOME/.cache/opencv/ocl4dnn";
      };

      # Merge only the device-access group into the existing login accounts;
      # account creation and home-directory policy stay with the host config.
      users.users = lib.genAttrs cfg.videoUsers (_: {
        extraGroups = [ "video" ];
      });
    }
    (lib.mkIf cfg.virtualVideo.enable {
      boot.extraModulePackages = [ config.boot.kernelPackages.v4l2loopback ];
      boot.kernelModules = [ "v4l2loopback" ];
      boot.extraModprobeConfig = ''
        options v4l2loopback devices=1 video_nr=${toString cfg.virtualVideo.deviceNumber} card_label="${cfg.virtualVideo.label}" exclusive_caps=1
      '';
    })
    (lib.mkIf cfg.hailo.usbDriver.enable {
      environment.systemPackages = [ hailoUsbDriver ];
      services.udev.packages = [ hailoUsbDriver ];
      # Firmware remains in the immutable store; the loader writes its version
      # marker in /lib, so tmpfiles creates the mutable compatibility location.
      systemd.tmpfiles.rules = [
        "d /lib 0755 root root -"
        "d /lib/firmware 0755 root root -"
        "d /lib/firmware/hailo 0755 root root -"
        "d /lib/firmware/hailo/hailo10h_usb 0755 root root -"
        "L+ /lib/firmware/hailo/hailo10h_usb/core-image-hailo-hailo10-usb-dongle.ext4 - - - - ${hailoUsbDriver}/lib/firmware/hailo/hailo10h_usb/core-image-hailo-hailo10-usb-dongle.ext4"
        "L+ /lib/firmware/hailo/hailo10h_usb/core-image-hailo-hailo10-usb-dongle-swu.ext4 - - - - ${hailoUsbDriver}/lib/firmware/hailo/hailo10h_usb/core-image-hailo-hailo10-usb-dongle-swu.ext4"
        "L+ /lib/firmware/hailo/hailo10h_usb/hailo-update-image-hailo10-usb-dongle.swu - - - - ${hailoUsbDriver}/lib/firmware/hailo/hailo10h_usb/hailo-update-image-hailo10-usb-dongle.swu"
        "f /lib/firmware/hailo/hailo10h_usb/version 0666 root root -"
      ];
    })
  ]);
}
