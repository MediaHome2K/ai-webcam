# NixOS integration 

# any debian like user to update ?

`follow-me.nix` is an optional NixOS module for installing the webcam application. It packages the Python environment and launcher, lets each user opt into `video` device access, optionally configures `v4l2loopback`, and can add the vendor Hailo-10H runtime/USB firmware support.

The module does **not** assume a particular hostname, username, GPU, filesystem layout, `/etc/nixos` tree, nixpkgs channel, or NixOS flake layout. Import it from an existing system configuration and set options for that machine.

## Basic installation

Copy or clone this project somewhere readable by the NixOS evaluator. Then import the module from your existing `configuration.nix` (adjust the path to the checkout):

```nix
{ ... }:
{
  imports = [
    /path/to/linux-motorized-camera-driver/nixos/follow-me.nix
  ];

  services.follow-me = {
    enable = true;
    # Add existing login accounts that should access /dev/video*.
    videoUsers = [ "alice" ];
  };
}
```

Rebuild and start the launcher in a graphical session:

```sh
sudo nixos-rebuild switch
follow-me --help
follow-me --no-start-reset
```

A system installation is optional. Without the NixOS module, the Python script can still be run directly on Linux if its runtime dependencies are installed; the script's Nix shell fallback provides ordinary OpenCV/UI dependencies, not the vendor Hailo runtime.

## Virtual camera (optional)

To make a copy of the camera stream available to other applications using `v4l2loopback`:

```nix
services.follow-me = {
  enable = true;
  videoUsers = [ "alice" ];
  virtualVideo = {
    enable = true;
    deviceNumber = 10;
    label = "FollowMe";
  };
};
```

The selected kernel must provide a compatible `config.boot.kernelPackages.v4l2loopback`. Rebuild and reboot if the module is not loaded. Other applications should use the virtual `/dev/video10` device (or the number you configured), not the physical camera that Follow Me is using. The login user needs to log out and back in after being added to `video`.

## Hailo-10H USB acceleration (optional)

Hailo's runtime wheel and Debian packages are vendor-provided components, not part of this repository. Obtain matching HailoRT **5.3.0 AMD64** files through Hailo's official distribution and comply with their license/redistribution terms. Do not publish the wheel, `.deb` files, firmware, or downloaded models unless their terms permit it. The wheel is for CPython 3.13 and x86_64 Linux; this module checks the host architecture and selects Python 3.13 when Hailo is enabled.

Provide local paths in your NixOS configuration; replace the example paths with where you store the files securely:

```nix
{ ... }:
{
  imports = [ /path/to/linux-motorized-camera-driver/nixos/follow-me.nix ];

  services.follow-me = {
    enable = true;
    videoUsers = [ "alice" ];
    hailo = {
      enable = true;
      pythonWheel = /secure/vendor/hailort-5.3.0-cp313-cp313-linux_x86_64.whl;
      runtimeDeb = /secure/vendor/hailort_5.3.0_amd64.deb;
      usbDriver.enable = true;
      usbDriverDeb = /secure/vendor/hailort-usb-driver_5.3.0_amd64.deb;
      # The provided udev rule grants access to this group (default: video).
      usbGroup = "video";
    };
  };
}
```

The USB driver option installs a udev rule and firmware integration for the Hailo-10H device. It is separate from the Python runtime option. Disable `hailo.usbDriver.enable` if you manage the loader/firmware another way or only need to use Hailo through an already-configured runtime. Runtime/API compatibility depends on the exact HailoRT and model versions.

The first object-detection run downloads the Hailo-10H YOLOv8n HEF into the user's `~/.cache/follow_me/models/` unless a model has already been provided. The Python script also includes NVIDIA CUDA, AMD Radeon/OpenCL, and CPU backends for the YOLO ONNX model. Choose automatic or preferred backend in Settings, or run `follow-me --objects --object-backend auto`. Detection is opt-in; normal startup remains YuNet face tracking. Object detections can be used to follow a COCO class, for example:

```sh
follow-me --track-object person --object-backend auto --no-start-reset
```

Hailo/NVIDIA/Radeon acceleration depends on hardware, driver/runtime, model and OpenCV build. The module defaults to a portable CPU-capable OpenCV build. CUDA-enabled OpenCV is an optional nixpkgs-specific customization: the current module's CUDA package path is intended for x86_64 and requires the CPython 3.13 environment (enable Hailo with matching vendor files); CUDA package attributes and GPU architecture support vary with nixpkgs. The Hailo vendor binary dependencies are x86_64-only. AMD OpenCL backend availability is determined at runtime and requires a working OpenCL ICD and an OpenCV build with DNN/OpenCL support.

## Model files and cache

No model binaries are bundled in this repository. The Python application can download YuNet and accelerator-specific object models into the current user's cache when needed. For NixOS, optional model paths are exposed as `services.follow-me.models.face`, `services.follow-me.models.hailoObject`, and `services.follow-me.models.nvidiaObject`; they default to `null`, so configure files you are permitted to use if you want store-managed models. Model paths copied into the Nix store may become readable to users of that Nix store; do not configure restricted files unless that is acceptable. Check the source and terms for each model. Environment overrides are also available:

- `FOLLOW_ME_FACE_MODEL`
- `FOLLOW_ME_OBJECT_MODEL`
- `FOLLOW_ME_NVIDIA_OBJECT_MODEL`

For individual users, prefer the `--model` and `--object-hef` command-line options where available. Per-user UI preferences live in `~/.config/follow_me/settings.json`, outside the Nix store.

## Integration details and caveats

- Set `services.follow-me.videoUsers` to existing login account names; do not hard-code your local account in the module.
- The `video` group grants access to video nodes. Access policies and group names can vary across distributions and local udev rules.
- The user tray requires a supported desktop notification-area host/StatusNotifier service. Use `--no-tray` for terminal mode, or `--preview-only` to inspect video without running tracking.
- Hardware PTZ resets move the camera. Use `--no-start-reset` when that motion is unsafe or undesired.
- The application can attempt recovery for the configured matching Hailo USB device and may call `sudo` to re-authorize it. Review the script's recovery behavior and your local sudo policy before using that feature.
- Validate package attributes, kernel-module compatibility, and accelerator support against your nixpkgs revision before rebuilding. This is a reusable module example, not a guarantee that every NixOS release provides identical CUDA/OpenCV/Hailo interfaces.
