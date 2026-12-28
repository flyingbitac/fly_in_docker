# Copyright (c) 2022-2024, The Isaac Lab Project Developers.
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

import argparse
import getpass
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from typing import Dict, List, Optional, Union

try:
    from .utils import (
        check_port_occupied,
        download_file,
        get_architecture,
        get_hostname,
        is_user_in_docker_group,
    )
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from utils import (
        check_port_occupied,
        download_file,
        get_architecture,
        get_hostname,
        is_user_in_docker_group,
    )


class ContainerInterface:
    """Helper class for managing DiffAero ROS 1 (Noetic) and ROS 2 (Jazzy) containers."""

    def __init__(
        self,
        work_dir: Path,
        custom_model_paths: List[str],
        alibaba_acr: bool,
        arm: bool,
        workspace_target: str = "/root/ws/workspace",
        gpu: bool = False,
        ros_version: int = 1,
        ros_domain_id: Optional[int] = None,
        gz_partition: Optional[str] = None,
    ):
        if ros_version not in (1, 2):
            raise ValueError(f"Unsupported ros_version: {ros_version!r} (expected 1 or 2).")

        self.ros_version = int(ros_version)
        self.arm64 = arm or (get_architecture() in ["aarch64", "arm64"])
        self.use_gpu = gpu
        self.work_dir = work_dir.resolve().expanduser()
        self.repo_root = Path(__file__).resolve().parent
        self.repo_name_acr = (
            "crpi-jq3nu6qbricb9zcb.cn-beijing.personal.cr.aliyuncs.com/zxh_in_bitac/drones"
        )
        self.pull_from_acr = alibaba_acr
        self.ros_domain_id = ros_domain_id
        self.gz_partition = gz_partition

        if self.ros_version == 1:
            self.context_dir = self.repo_root.joinpath("resources")
            if self.arm64:
                self.composefile_dir: Optional[Path] = self.repo_root.joinpath(
                    "docker-compose.arm64.yml"
                )
                self.dockerfile_path = self.repo_root.joinpath(
                    "dockerfiles", "Dockerfile.arm64.v1.1"
                )
                if gpu:
                    print(
                        "[WARNING] --gpu requested, but there is no arm64 GPU "
                        "image variant. Using deploy-arm64-v1.1 without GPU "
                        "passthrough."
                    )
                    self.use_gpu = False
                self.tag = "deploy-arm64-v1.1"
            else:
                self.composefile_dir = self.repo_root.joinpath("docker-compose.yml")
                if gpu:
                    if (
                        shutil.which("nvidia-smi") is None
                        or shutil.which("nvidia-container-cli") is None
                    ):
                        print(
                            "[WARNING] --gpu requested, but the NVIDIA driver or "
                            "container toolkit was not detected on the host. "
                            "Using deploy-v1.1 without GPU passthrough."
                        )
                        self.use_gpu = False
                        self.tag = "deploy-v1.1"
                        self.dockerfile_path = self.repo_root.joinpath(
                            "dockerfiles", "Dockerfile.v1.1"
                        )
                    else:
                        self.tag = "deploy-v1.1-gpu"
                        self.dockerfile_path = self.repo_root.joinpath(
                            "dockerfiles", "Dockerfile.v1.1-gpu"
                        )
                else:
                    self.tag = "deploy-v1.1"
                    self.dockerfile_path = self.repo_root.joinpath(
                        "dockerfiles", "Dockerfile.v1.1"
                    )
            self.repo_name = "deathhorn/onboard_env"
            self.container_name = f"{str(self.work_dir)}-{self.tag}"[1:].replace("/", "_")
        else:
            self.composefile_dir = None
            self.dockerfile_path = self.repo_root.joinpath(
                "dockerfiles",
                "Dockerfile.arm64.jazzy" if self.arm64 else "Dockerfile.jazzy",
            )
            self.context_dir = self.repo_root
            self.tag = "latest"
            self.repo_name = "deploy-arm64-jazzy" if self.arm64 else "deploy-jazzy"
            if self.use_gpu:
                if (
                    self.arm64
                    or shutil.which("nvidia-smi") is None
                    or shutil.which("nvidia-container-cli") is None
                ):
                    print(
                        "[WARNING] --gpu requested, but NVIDIA driver/container toolkit "
                        "was not detected (or running on arm64). Continuing with CPU/Mesa EGL."
                    )
                    self.use_gpu = False
            self.container_name = (
                f"{str(self.work_dir)}-{self.repo_name}"[1:].replace("/", "_")
            )

        self.image_id: Optional[str] = None
        if self.does_image_exist():
            self.image_id = self.get_image_id()

        self.host_name = get_hostname()

        assert is_user_in_docker_group(), dedent(f"""
            The current user is not in the 'docker' group. Please add the user to the 'docker' group and restart the terminal:
            `sudo usermod -a -G docker {getpass.getuser()}`
        """)

        self.runtime_resources_dir = self.repo_root.joinpath("runtime_resources")
        self.mounted_volumes: List[Dict[str, Union[str, bool]]] = []
        self.mount_volume(source=self.work_dir, target=Path(workspace_target))
        if Path("/tmp/.X11-unix").exists():
            self.mount_volume(source=Path("/tmp/.X11-unix"), target=Path("/tmp/.X11-unix"))
        xauth = Path("~/.Xauthority").expanduser()
        if xauth.is_file():
            self.mount_volume(source=xauth, target=Path("/root/.Xauthority"))
        self.mount_volume(source=self.work_dir.joinpath("ros_log"), target=Path("/root/.ros/log"))

        if self.ros_version == 1:
            if not self.arm64:
                self.mount_volume(
                    source=self.runtime_resources_dir.joinpath("px4_setup.bash"),
                    target=Path("/root/ws/px4_setup.bash"),
                    read_only=True,
                )
        else:
            if not self.arm64:
                px4_setup = self.runtime_resources_dir.joinpath("px4_setup_ros2.bash")
                if px4_setup.is_file():
                    self.mount_volume(
                        source=px4_setup,
                        target=Path("/root/ws/px4_setup_ros2.bash"),
                        read_only=True,
                    )
            if os.path.exists("/usr/lib/librknnrt.so"):
                self.mount_volume(
                    source=Path("/usr/lib/librknnrt.so"),
                    target=Path("/usr/lib/librknnrt.so"),
                    read_only=True,
                )
            if os.path.exists("/usr/include/rknn_api.h"):
                self.mount_volume(
                    source=Path("/usr/include/rknn_api.h"),
                    target=Path("/usr/include/rknn_api.h"),
                    read_only=True,
                )
            if self.arm64 and os.path.exists("/dev"):
                self.mount_volume(source=Path("/dev"), target=Path("/dev"))

        # keep the environment variables from the current environment
        self.environ = os.environ
        self.custom_model_paths = custom_model_paths

    @property
    def image_name(self) -> str:
        if self.pull_from_acr:
            acr_tag = self.repo_name if self.ros_version == 2 else self.tag
            return f"{self.repo_name_acr}:{acr_tag}"
        return f"{self.repo_name}:{self.tag}"

    def get_image_id(self, image_name: Optional[str] = None) -> str:
        """Get the image ID of the Docker image."""
        result = subprocess.run(
            ["docker", "images", "--format", "{{.ID}},{{.Repository}}:{{.Tag}}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        target_name = image_name or self.image_name
        for line in result.splitlines():
            if not line or "," not in line:
                continue
            img_id, name = line.split(",", 1)
            if name == target_name:
                return img_id
        raise RuntimeError(f"Image '{target_name}' not found. Please pull or build the image first.")

    def add_custom_drone_model(self, model_path: str):
        model_dir = Path(model_path).expanduser().resolve()
        container_px4_path = Path("/root/ws/PX4-Autopilot")
        if self.ros_version == 1:
            files = os.listdir(model_dir)
            romfs_file = ""
            model_mounted = False
            airframe_mounted = False
            for file in files:
                file_path = model_dir.joinpath(file).resolve()
                if os.path.isdir(file_path):
                    model_mounted = True
                    target = container_px4_path.joinpath(
                        "Tools/simulation/gazebo-classic/sitl_gazebo-classic/models", file
                    )
                    self.mount_volume(source=file_path, target=target, type="bind", read_only=True)
                    print(f"Mounted custom drone model directory: {file_path} to {target}")
                elif not file.endswith(".yaml"):
                    airframe_mounted = True
                    romfs_file = file
                    target = container_px4_path.joinpath(
                        "ROMFS/px4fmu_common/init.d-posix/airframes", file
                    )
                    self.mount_volume(source=file_path, target=target, type="bind", read_only=True)
                    print(f"Mounted custom drone model file: {file_path} to {target}")
                    build_target = container_px4_path.joinpath(
                        "build/px4_sitl_default/etc/init.d-posix/airframes", file
                    )
                    self.mount_volume(
                        source=file_path, target=build_target, type="bind", read_only=True
                    )
                    print(f"Mounted custom drone airframe: {file_path} to {build_target}")
            assert model_mounted, "Model directory mounting failed. Please check the model directory."
            assert airframe_mounted, "Airframe file mounting failed. Please check the model Airframe file."
            self.model_cmake_list.insert(-2, f"\t{romfs_file}\n")
            source = self.runtime_resources_dir.joinpath("model_CMakeLists_mount.txt")
            with open(source, "w") as f:
                f.writelines(self.model_cmake_list)
            mount_sources = [str(mount["source"]) for mount in self.mounted_volumes]
            if all(str(source) != mount_source for mount_source in mount_sources):
                target = container_px4_path.joinpath(
                    "ROMFS/px4fmu_common/init.d-posix/airframes/CMakeLists.txt"
                )
                self.mount_volume(source=source, target=target, type="bind", read_only=True)
            return

        model_mounted = False
        airframe_mounted = False
        for entry in sorted(model_dir.iterdir()):
            if entry.is_dir():
                model_mounted = True
                target = container_px4_path.joinpath("Tools/simulation/gz/models", entry.name)
                self.mount_volume(source=entry, target=target, type="bind", read_only=True)
                print(f"Mounted custom gz model directory: {entry} to {target}")
            elif entry.is_file() and not entry.name.endswith(".yaml"):
                airframe_mounted = True
                target = container_px4_path.joinpath(
                    "ROMFS/px4fmu_common/init.d-posix/airframes", entry.name
                )
                self.mount_volume(source=entry, target=target, type="bind", read_only=True)
                build_target = container_px4_path.joinpath(
                    "build/px4_sitl_default/etc/init.d-posix/airframes", entry.name
                )
                self.mount_volume(source=entry, target=build_target, type="bind", read_only=True)
                print(f"Mounted custom drone airframe: {entry} to {build_target}")
        assert model_mounted or airframe_mounted, (
            f"No model directory or airframe file found in {model_dir}."
        )

    def mount_volume(
        self,
        source: Path,
        target: Path,
        type: str = "bind",
        read_only: bool = False,
    ):
        """Mount a volume to the container."""
        if type == "bind" and not os.path.exists(source):
            os.makedirs(source, exist_ok=True)
        self.mounted_volumes.append(
            {
                "source": str(source),
                "target": str(target),
                "type": type,
                "read_only": read_only,
            }
        )

    def mount_args(self) -> List[str]:
        os.makedirs(self.work_dir.joinpath("ros_log"), exist_ok=True)
        args: List[str] = []
        for mount in self.mounted_volumes:
            spec = f"type={mount['type']},source={mount['source']},target={mount['target']}"
            if mount["read_only"]:
                spec += ",readonly"
            args.extend(["--mount", spec])
        return args

    def get_running_container_name(self) -> Optional[str]:
        """Return the running container name matching this interface, or None."""
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        prefix = f"{self.container_name}-ros" if self.ros_version == 1 else f"{self.container_name}-"
        for name in (line.strip() for line in result.splitlines() if line.strip()):
            if name == self.container_name or name.startswith(prefix):
                return name
        return None

    def does_image_exist(self) -> bool:
        """Check if the Docker image exists."""
        result = subprocess.run(
            ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        names = [line.strip() for line in result.splitlines()]
        return self.image_name in names

    def get_resources(self):
        """Download necessary resources to build the ROS 1 image if they do not exist."""
        if not os.path.exists(self.context_dir):
            os.makedirs(self.context_dir)
        download_file(
            url="https://github.com/acados/tera_renderer/releases/download/v0.0.34/t_renderer-v0.0.34-linux",
            dest=str(self.context_dir.joinpath("t_renderer")),
        )
        download_file(
            url="https://github.com/IntelRealSense/librealsense/blob/master/config/99-realsense-libusb.rules",
            dest=str(self.context_dir.joinpath("99-realsense-libusb.rules")),
        )

    def build(self):
        http_proxy = self.environ.get("http_proxy") or self.environ.get("HTTP_PROXY", "")
        https_proxy = self.environ.get("https_proxy") or self.environ.get("HTTPS_PROXY", "")

        if self.ros_version == 1:
            command = [
                "docker",
                "compose",
                "--file",
                self.composefile_dir,
                "up",
                "--build",
                "--no-start",
            ]
            env = {
                **self.environ,
                "HOSTNAME": self.host_name,
                "http_proxy": http_proxy,
                "https_proxy": https_proxy,
            }
            if len(http_proxy) > 0:
                print(f"[INFO] Using HTTP proxy {http_proxy} for building the image.")
            if len(https_proxy) > 0:
                print(f"[INFO] Using HTTPS proxy {https_proxy} for building the image.")
            if len(http_proxy) == 0 and len(https_proxy) == 0:
                print(
                    "[WARNING] No proxy environment variables found. Building without proxy. "
                    "The build may stuck or fail if the network is restricted."
                )
            subprocess.run(command, check=True, cwd=self.repo_root, env=env)
            # The amd64 compose file builds both the base and the GPU image.
            tags = ["deploy-arm64-v1.1"] if self.arm64 else ["deploy-v1.1", "deploy-v1.1-gpu"]
            for t in tags:
                built_image_name = f"{self.repo_name}:{t}"
                self.image_id = self.get_image_id(built_image_name)
                tag_command = ["docker", "tag", self.image_id, f"{self.repo_name_acr}:{t}"]
                subprocess.run(tag_command, check=True)
            return

        command = [
            "docker",
            "build",
            "--network=host",
            "-f",
            str(self.dockerfile_path),
            "-t",
            f"{self.repo_name}:{self.tag}",
            "--build-arg",
            f"HTTP_PROXY={http_proxy}",
            "--build-arg",
            f"HTTPS_PROXY={https_proxy}",
        ]
        for extra_arg in ("BASE_IMAGE", "OSQP_TARBALL", "UXRCE_AGENT_TARBALL", "PX4_MSGS_TARBALL"):
            val = self.environ.get(extra_arg)
            if val:
                command.extend(["--build-arg", f"{extra_arg}={val}"])
        command.append(str(self.context_dir))
        if http_proxy or https_proxy:
            print(
                f"[INFO] Building {self.repo_name}:{self.tag} "
                f"with proxy HTTP={http_proxy} HTTPS={https_proxy}"
            )
        else:
            print(f"[INFO] Building {self.repo_name}:{self.tag} without proxy")
        subprocess.run(command, check=True, cwd=self.repo_root, env=self.environ)
        self.image_id = self.get_image_id(f"{self.repo_name}:{self.tag}")

    def pull(self):
        if self.does_image_exist():
            print(f"[INFO] The image '{self.image_name}' already exists. No need to pull it again.")
            return
        subprocess.run(["docker", "pull", self.image_name], check=True, text=True)
        self.image_id = self.get_image_id()
        if self.pull_from_acr:
            subprocess.run(
                ["docker", "tag", self.image_id, f"{self.repo_name}:{self.tag}"],
                check=True,
            )

    def _pick_ros_domain_id(self) -> int:
        if self.ros_domain_id is not None:
            return self.ros_domain_id
        env_domain = self.environ.get("ROS_DOMAIN_ID")
        if env_domain is not None and env_domain.isdigit():
            return int(env_domain)
        if self.ros_version == 2 and self.arm64:
            return 0
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        used = set()
        pattern = re.compile(r"-domain(\d+)")
        for line in result.splitlines():
            match = pattern.search(line)
            if match:
                used.add(int(match.group(1)))
        domain_id = 1
        while domain_id in used and domain_id < 101:
            domain_id += 1
        return domain_id

    def start(self):
        running = self.get_running_container_name()
        if running is not None:
            print(f"[INFO] The container '{running}' is already running.")
            return

        if self.ros_version == 1:
            if not self.does_image_exist():
                raise RuntimeError(
                    f"The image '{self.image_name}' does not exist. "
                    "Please pull or build it first by `python docker.py pull/build`."
                )
            self.image_id = self.get_image_id()
            ros_port = self._get_ros_ports()
            gazebo_port = self._get_gazebo_ports()
            container_name_with_port = f"{self.container_name}-ros{ros_port}-gazebo{gazebo_port}"
            print(
                f"[INFO] The image '{self.image_name}' already exists. "
                f"Starting the container \"{container_name_with_port}\""
            )

            with open(self.runtime_resources_dir.joinpath("model_CMakeLists.txt"), "r") as f:
                self.model_cmake_list = f.readlines()

            for model_path in self.custom_model_paths:
                self.add_custom_drone_model(model_path)

            # expose the host NVIDIA GPU when the GPU image was selected
            gpu_args = ["--gpus", "all"] if self.use_gpu else []

            command = [
                "docker",
                "run",
                "--rm",
                "-dit",
                "--name",
                container_name_with_port,
                "--hostname",
                self.host_name,
                *self.mount_args(),
                "--env=TZ=:PRC",  # set timezone to China Standard Time
                f"--env=DISPLAY={os.environ.get('DISPLAY', ':0')}",
                f"--env=ROS_HOSTNAME={self.host_name}",
                f"--env=ROS_MASTER_URI=http://{self.host_name}:{ros_port}/",
                f"--env=GAZEBO_MASTER_URI=http://{self.host_name}:{gazebo_port}",  # no trailing slash
                "--privileged",  # for USB ports access
                "--network=host",
                *gpu_args,
                self.image_id,
            ]
            subprocess.run(command, check=False)
            return

        if not self.does_image_exist():
            raise RuntimeError(
                f"The image '{self.image_name}' does not exist. "
                "Build it first via `python3 docker.py build`."
            )
        self.image_id = self.get_image_id()
        domain_id = self._pick_ros_domain_id()
        gz_partition = self.gz_partition or f"diffaero_ros2_{domain_id}"
        gz_ip = (self.environ.get("GZ_IP") or "").strip() or "127.0.0.1"
        container_name_full = f"{self.container_name}-domain{domain_id}"
        print(
            f"[INFO] Starting '{container_name_full}' from '{self.image_name}' "
            f"(ROS_DOMAIN_ID={domain_id}, GZ_PARTITION={gz_partition}, GZ_IP={gz_ip}, gpu={self.use_gpu})"
        )

        for model_path in self.custom_model_paths:
            self.add_custom_drone_model(model_path)

        gpu_args = []
        if self.use_gpu:
            gpu_args = [
                "--gpus",
                "all",
                "--env=NVIDIA_VISIBLE_DEVICES=all",
                "--env=NVIDIA_DRIVER_CAPABILITIES=graphics,utility,compute",
            ]

        command = [
            "docker",
            "run",
            "--rm",
            "-dit",
            "--name",
            container_name_full,
            "--hostname",
            self.host_name,
            *self.mount_args(),
            "--env=TZ=:PRC",
            f"--env=DISPLAY={os.environ.get('DISPLAY', ':0')}",
            f"--env=ROS_DOMAIN_ID={domain_id}",
            f"--env=GZ_PARTITION={gz_partition}",
            f"--env=GZ_IP={gz_ip}",
            "--env=RMW_IMPLEMENTATION=rmw_cyclonedds_cpp",
            "--privileged",
            "--network=host",
            *gpu_args,
            self.image_id,
        ]
        subprocess.run(command, check=True)

    def enter(self):
        """Enter the running container by executing a bash shell."""
        running_container_name = self.get_running_container_name()
        if running_container_name is None:
            raise RuntimeError(f"The container '{self.container_name}' is not running.")
        print(f"[INFO] Entering '{running_container_name}'...\n")
        subprocess.run(
            [
                "docker",
                "exec",
                "--interactive",
                "--tty",
                f"--env=DISPLAY={os.environ.get('DISPLAY', ':0')}",
                running_container_name,
                "bash",
            ]
        )

    def stop(self):
        """Stop the running container."""
        running_container_name = self.get_running_container_name()
        if running_container_name is None:
            raise RuntimeError(f"Can't stop container '{self.container_name}' as it is not running.")
        print(f"[INFO] Stopping '{running_container_name}'...\n")
        subprocess.run(["docker", "stop", running_container_name], check=False, env=self.environ)

    def _get_ros_ports(self) -> int:
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        pattern = re.compile(r"-ros(\d+)")
        ros_ports = set()
        for line in result.splitlines():
            match = pattern.search(line)
            if match:
                ros_ports.add(int(match.group(1)))
        base_port = 11311
        while base_port in ros_ports or check_port_occupied(base_port):
            print(f"[WARNING] Port {base_port} is already occupied. Trying the next port...")
            base_port += 1
        print(f"[INFO] Using port {base_port} for ROS master.")
        return base_port

    def _get_gazebo_ports(self) -> int:
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        pattern = re.compile(r"-gazebo(\d+)")
        gazebo_ports = set()
        for line in result.splitlines():
            match = pattern.search(line)
            if match:
                gazebo_ports.add(int(match.group(1)))
        base_port = 11345
        while base_port in gazebo_ports or check_port_occupied(base_port):
            print(f"[WARNING] Port {base_port} is already occupied. Trying the next port...")
            base_port += 1
        print(f"[INFO] Using port {base_port} for Gazebo.")
        return base_port


def _add_common_cli_args(
    target_parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
    default_ros: int = 1,
) -> None:
    def _opt(default_val):
        return argparse.SUPPRESS if suppress_defaults else default_val

    target_parser.add_argument(
        "--ros",
        type=int,
        choices=[1, 2],
        default=_opt(default_ros),
        help="ROS generation to target: 1 (ROS 1 Noetic, default) or 2 (ROS 2 Jazzy).",
    )
    target_parser.add_argument(
        "-d", "--dir", default=_opt(os.getcwd()),
        help="Workspace directory to mount in the container.",
    )
    target_parser.add_argument(
        "-a", "--use_alibaba_acr", "--acr", action="store_true", default=_opt(False),
        help="Pull from Alibaba ACR instead of Docker Hub / local image.",
    )
    target_parser.add_argument(
        "--arm", action="store_true", default=_opt(False),
        help="Target arm64 mode.",
    )
    target_parser.add_argument(
        "--gpu", action="store_true", default=_opt(False),
        help=(
            "Enable host NVIDIA GPU passthrough (ROS 1: deploy-v1.1-gpu; "
            "ROS 2: --gpus all for Gazebo Harmonic headless EGL)."
        ),
    )
    target_parser.add_argument(
        "--domain-id", type=int, default=_opt(None),
        help="Explicit ROS_DOMAIN_ID for ROS 2 (default 0 on arm64, auto-assigned on x86).",
    )
    target_parser.add_argument(
        "--gz-partition", type=str, default=_opt(None),
        help="Explicit GZ_PARTITION for ROS 2 Gazebo Harmonic transport isolation.",
    )
    target_parser.add_argument(
        "-c", "--custom_model_path", type=str, action="append", default=_opt([]),
        help="Path to a custom drone model/airframe directory.",
    )


def parse_cli_args(
    argv: Optional[List[str]] = None,
    default_ros: int = 1,
) -> argparse.Namespace:
    if default_ros not in (1, 2):
        raise ValueError(f"Unsupported default_ros: {default_ros!r} (expected 1 or 2).")

    parser = argparse.ArgumentParser(
        description=(
            "Utility for managing DiffAero ROS 1 (Noetic) and ROS 2 (Jazzy) Docker containers. "
            "Run `docker login --username=zxhomo crpi-jq3nu6qbricb9zcb.cn-beijing.personal.cr.aliyuncs.com` "
            "to login to the Alibaba ACR registry."
        )
    )
    _add_common_cli_args(parser, suppress_defaults=False, default_ros=default_ros)

    subparsers = parser.add_subparsers(dest="command")
    for cmd_name, help_text in (
        ("start", "Start the container in detached mode."),
        ("enter", "Open an interactive bash shell in the container."),
        ("stop", "Stop the running container."),
        ("pull", "Pull the docker image from the registry."),
        ("build", "Build the docker image from the Dockerfile / docker-compose definition."),
    ):
        sub = subparsers.add_parser(cmd_name, help=help_text)
        _add_common_cli_args(sub, suppress_defaults=True, default_ros=default_ros)

    return parser.parse_args(argv)


def main(args: argparse.Namespace):
    if not shutil.which("docker"):
        raise RuntimeError(
            "Docker is not installed! Please install Docker following "
            "https://docs.docker.com/engine/install/ubuntu/ and try again."
        )

    ci = ContainerInterface(
        work_dir=Path(args.dir).expanduser(),
        custom_model_paths=args.custom_model_path,
        alibaba_acr=args.use_alibaba_acr,
        arm=args.arm,
        gpu=args.gpu,
        ros_version=args.ros,
        ros_domain_id=args.domain_id,
        gz_partition=args.gz_partition,
    )

    if args.command is None:
        ci.start()
        ci.enter()
    elif args.command == "start":
        ci.start()
    elif args.command == "enter":
        ci.enter()
    elif args.command == "stop":
        ci.stop()
    elif args.command == "pull":
        ci.pull()
    elif args.command == "build":
        ci.build()
    else:
        raise RuntimeError(f"Invalid command provided: {args.command}. Please check the help message.")


if __name__ == "__main__":
    main(parse_cli_args())
