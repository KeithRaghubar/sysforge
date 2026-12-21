"""Role detection for the installed graphics stack (4.1.0-F2).

Every test builds the local-DB views (`files`, `fields`, `versions`) inline, so
nothing here reads the host's pacman database.
"""
from __future__ import annotations

import pytest

from sysforge.primitives import graphics_stack, pacman
from sysforge.primitives.graphics_stack import ROLE_ORDER, graphics_packages


def _gp(files, fields=None, versions=None):
    """`graphics_packages` over *files*, with `%BASE%` = own name and version
    ``1-1`` unless *fields* / *versions* say otherwise."""
    names = set(files) | set(fields or {})
    full_fields = {n: {"%BASE%": [n], "%DEPENDS%": [], "%PROVIDES%": []} for n in names}
    for name, f in (fields or {}).items():
        full_fields[name].update(f)
    full_files = {n: [] for n in names} | files
    return graphics_packages(files=full_files, fields=full_fields,
                             versions={n: "1-1" for n in names} | (versions or {}))


def test_role_order_is_the_display_order():
    assert ROLE_ORDER == (
        "compositor", "Wayland session", "XWayland", "X server", "Wayland",
        "OpenGL/EGL driver", "EGL vendor", "EGL platform", "GL dispatch (glvnd)", "GBM",
        "Vulkan driver", "Vulkan loader", "Vulkan layer", "VA-API driver", "VA-API runtime",
        "VDPAU driver", "VDPAU runtime", "DRM", "Kernel driver")


def test_roles_come_from_owned_files():
    pkgs = _gp({"mesa": ["usr/lib/libgallium-26.3.so", "usr/share/glvnd/egl_vendor.d/50_mesa.json",
                         "usr/lib/libgbm.so.1", "usr/lib/dri/radeonsi_drv_video.so"],
                "vulkan-icd-loader-git": ["usr/lib/libvulkan.so.1"],
                "egl-wayland-git": ["usr/share/egl/egl_external_platform.d/10_nvidia_wayland.json"],
                "nvidia-open-dkms": ["usr/src/nvidia-620.85.02/dkms.conf"],
                "xorg-xwayland-git": ["usr/bin/Xwayland"],
                "cosmic-session-git": ["usr/share/wayland-sessions/cosmic.desktop"],
                "zstd": ["usr/lib/libzstd.so.1"]},
               versions={"mesa": "1:26.3.2-2"})
    assert pkgs["mesa"].roles == ("OpenGL/EGL driver", "EGL vendor", "GBM", "VA-API driver")
    assert pkgs["mesa"].version == "1:26.3.2-2" and not pkgs["mesa"].lib32
    assert pkgs["vulkan-icd-loader-git"].roles == ("Vulkan loader",)
    assert pkgs["egl-wayland-git"].roles == ("EGL platform",)
    assert pkgs["nvidia-open-dkms"].roles == ("Kernel driver",)
    assert pkgs["xorg-xwayland-git"].roles == ("XWayland",)
    assert pkgs["cosmic-session-git"].roles == ("Wayland session",)
    assert "zstd" not in pkgs


@pytest.mark.parametrize("path,role", [
    ("usr/share/vulkan/icd.d/radeon_icd.json", "Vulkan driver"),
    ("usr/share/vulkan/explicit_layer.d/VkLayer_khronos_validation.json", "Vulkan layer"),
    ("usr/lib/dri/radeonsi_dri.so", "OpenGL/EGL driver"),
    ("usr/lib/libGLX_mesa.so.0", "OpenGL/EGL driver"),
    ("usr/lib/libEGL.so.1", "GL dispatch (glvnd)"),
    ("usr/lib/libOpenGL.so.0", "GL dispatch (glvnd)"),
    ("usr/lib/gbm/nvidia-drm_gbm.so", "GBM"),
    ("usr/lib/libva.so.2", "VA-API runtime"),
    ("usr/lib/vdpau/libvdpau_nvidia.so.1", "VDPAU driver"),
    ("usr/lib/libvdpau.so.1", "VDPAU runtime"),
    ("usr/lib/libdrm.so.2", "DRM"),
    ("usr/lib/libwayland-client.so.0", "Wayland"),
    ("usr/bin/Xorg", "X server"),
])
def test_each_path_rule(path, role):
    assert _gp({"p": [path]})["p"].roles == (role,)


def test_lib32_package_is_in_the_stack_with_32bit_roles():
    pkgs = _gp({"lib32-mesa": ["usr/lib32/libgallium-26.3.so"],
                "lib32-vulkan-icd-loader-git": ["usr/lib32/libvulkan.so.1"]})
    assert pkgs["lib32-mesa"].roles == ("OpenGL/EGL driver (32-bit)",)
    assert pkgs["lib32-mesa"].lib32
    assert pkgs["lib32-vulkan-icd-loader-git"].roles == ("Vulkan loader (32-bit)",)


def test_lib32_package_with_a_shared_data_file_is_still_32bit():
    """lib32-mangohud's layer manifest lives under usr/share, not usr/lib32."""
    pkgs = _gp({"lib32-mangohud": ["usr/lib32/mangohud/libMangoHud.so",
                                   "usr/share/vulkan/implicit_layer.d/MangoHud.x86.json"]})
    assert pkgs["lib32-mangohud"].roles == ("Vulkan layer (32-bit)",)
    assert pkgs["lib32-mangohud"].lib32


def test_lib32_twin_with_no_role_file_takes_its_64bit_roles():
    """lib32-egl-wayland-git ships only the library; the platform manifest is
    in egl-wayland-git, so it rides along as that package's 32-bit twin."""
    pkgs = _gp({"egl-wayland-git": ["usr/lib/libnvidia-egl-wayland.so.1",
                                    "usr/share/egl/egl_external_platform.d/10_nvidia_wayland.json"],
                "lib32-egl-wayland-git": ["usr/lib32/libnvidia-egl-wayland.so.1"],
                "lib32-zstd": ["usr/lib32/libzstd.so.1"]})
    assert pkgs["lib32-egl-wayland-git"].roles == ("EGL platform (32-bit)",)
    assert pkgs["lib32-egl-wayland-git"].lib32
    assert "lib32-zstd" not in pkgs


def test_package_with_64bit_and_32bit_files_keeps_plain_roles():
    pkgs = _gp({"multi": ["usr/lib/libvulkan.so.1", "usr/lib32/libvulkan.so.1"]})
    assert pkgs["multi"].roles == ("Vulkan loader",) and not pkgs["multi"].lib32


def test_stock_kernel_is_not_a_kernel_driver():
    mods = "usr/lib/modules/6.18.1-arch1-1"
    pkgs = _gp({"linux": [f"{mods}/kernel/drivers/gpu/drm/amd/amdgpu/amdgpu.ko.zst",
                          f"{mods}/kernel/fs/ext4/ext4.ko.zst"],
                "nvidia-open": [f"{mods}/extramodules/nvidia.ko.zst",
                                f"{mods}/extramodules/nvidia-drm.ko.zst"]})
    assert "linux" not in pkgs
    assert pkgs["nvidia-open"].roles == ("Kernel driver",)


def test_xen_module_is_not_an_xe_gpu_module():
    pkgs = _gp({"xen-mods": ["usr/lib/modules/6.18.1-arch1-1/extramodules/xen-blkfront.ko.zst"]})
    assert "xen-mods" not in pkgs


# Real repo depends (pacman -Si, 2026-12-20), trimmed to the names that decide.
_COMPOSITORS = [
    ("cosmic-comp-git", ["fontconfig", "libdisplay-info", "libseat.so=1-64", "libinput",
                         "mesa", "wayland"]),
    ("gamescope-nvidia", ["libinput", "libdisplay-info", "seatd", "xorg-xwayland"]),
    ("weston", ["wayland", "libinput", "libdisplay-info", "seatd"]),
    ("kwin", ["libdisplay-info", "libinput", "wayland"]),
    ("mutter", ["libdisplay-info", "libinput", "wayland", "xorg-xwayland"]),
    ("labwc", ["libinput", "seatd", "wayland"]),
    ("niri", ["libdisplay-info", "libinput", "seatd"]),
    ("sway", ["libinput", "wlroots0.20"]),
    ("cage", ["wayland", "wlroots0.20"]),
    ("hyprland", ["aquamarine", "libinput", "wayland", "xorg-xwayland"]),
]
_BACKEND_LIBS = {
    "wlroots0.20": {"%DEPENDS%": ["libdisplay-info.so=4-64", "libinput", "libseat.so=1-64"]},
    "aquamarine": {"%DEPENDS%": ["libdisplay-info", "libinput", "seatd", "wayland"]},
    "seatd": {"%PROVIDES%": ["libseat.so=1-64"]},
}


@pytest.mark.parametrize("name,depends", _COMPOSITORS)
def test_compositor_rule(name, depends):
    fields = {name: {"%DEPENDS%": depends}} | _BACKEND_LIBS
    pkgs = _gp({name: [f"usr/bin/{name}"],
                "wlroots0.20": ["usr/lib/libwlroots-0.20.so"],
                "aquamarine": ["usr/lib/libaquamarine.so.8"]}, fields=fields)
    assert pkgs[name].roles[0] == "compositor"
    assert "wlroots0.20" not in pkgs and "aquamarine" not in pkgs


# Real depends of packages that use libinput but draw no outputs themselves.
@pytest.mark.parametrize("name,depends", [
    ("qt6-base", ["libdrm", "libinput", "mesa", "wayland"]),
    ("cosmic-osd-git", ["cosmic-randr-git", "libinput", "wayland"]),
    ("cosmic-workspaces-git", ["libinput", "libxkbcommon", "mesa", "wayland"]),
    ("vulkan-radeon", ["libdisplay-info", "libdrm", "wayland"]),
])
def test_libinput_clients_are_not_compositors(name, depends):
    pkgs = _gp({name: [f"usr/bin/{name}"], "mesa": ["usr/lib/libgbm.so.1"]},
               fields={name: {"%DEPENDS%": depends}})
    assert name not in pkgs


def test_backend_depends_without_a_binary_is_not_a_compositor():
    pkgs = _gp({"libfoo": ["usr/lib/libfoo.so.1"]},
               fields={"libfoo": {"%DEPENDS%": ["libinput", "seatd"]}})
    assert "libfoo" not in pkgs


def test_compositor_role_comes_first():
    pkgs = _gp({"weston": ["usr/bin/weston", "usr/share/wayland-sessions/weston.desktop"]},
               fields={"weston": {"%DEPENDS%": ["libinput", "seatd"]}})
    assert pkgs["weston"].roles == ("compositor", "Wayland session")


def test_split_sibling_rides_along_and_headers_do_not():
    pkgs = _gp({"wayland-git": ["usr/lib/libwayland-client.so.0"],
                "wayland-docs-git": ["usr/share/doc/wayland/index.html"],
                "vulkan-headers": ["usr/include/vulkan/vulkan.h"]},
               fields={"wayland-docs-git": {"%BASE%": ["wayland-git"]}})
    assert pkgs["wayland-docs-git"].roles == ("part of wayland-git",)
    assert "vulkan-headers" not in pkgs


def test_roles_follow_role_order_and_dedupe():
    pkgs = _gp({"nvidia-utils": [
        "usr/share/vulkan/icd.d/nvidia_icd.json",
        "usr/lib/libGLX_nvidia.so.0",
        "usr/share/vulkan/implicit_layer.d/nvidia_layers.json",
        "usr/share/glvnd/egl_vendor.d/10_nvidia.json",
        "usr/lib/gbm/nvidia-drm_gbm.so",
        "usr/share/vulkan/icd.d/nvidia_icd_vksc.json",
    ]})
    assert pkgs["nvidia-utils"].roles == (
        "OpenGL/EGL driver", "EGL vendor", "GBM", "Vulkan driver", "Vulkan layer")


def test_graphics_stack_names_is_the_classified_set(monkeypatch):
    monkeypatch.setattr(graphics_stack, "graphics_packages",
                        lambda **_: {"mesa": None, "wayland": None})
    assert graphics_stack.graphics_stack_names() == {"mesa", "wayland"}


def test_get_all_package_files_reads_every_entry(tmp_path):
    for name, ver, paths in (
            ("mesa", "1:26.3.2-2", ["usr/", "usr/lib/", "usr/lib/libgbm.so.1"]),
            ("wayland-git", "1.26.0.r16-1", ["usr/lib/libwayland-client.so.0"])):
        d = tmp_path / f"{name}-{ver}"
        d.mkdir()
        (d / "desc").write_text(f"%NAME%\n{name}\n\n")
        (d / "files").write_text("%FILES%\n" + "\n".join(paths)
                                 + "\n\n%BACKUP%\netc/foo.conf\tabc\n")
    (tmp_path / "ALPM_DB_VERSION").write_text("9\n")
    out = pacman.get_all_package_files(root=tmp_path)
    assert out == {"mesa": ["usr/lib/libgbm.so.1"],
                   "wayland-git": ["usr/lib/libwayland-client.so.0"]}


def test_vdpau_trace_library_is_not_a_driver():
    pkgs = _gp({"libvdpau": ["usr/lib/libvdpau.so.1", "usr/lib/vdpau/libvdpau_trace.so.1"]})
    assert pkgs["libvdpau"].roles == ("VDPAU runtime",)
