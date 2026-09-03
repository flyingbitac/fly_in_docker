# Copyright (c) 2022-2024, The Isaac Lab Project Developers.
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

import os
import sys
import shutil
import subprocess
from pathlib import Path
from typing import Any, List, Dict, Optional, Union
import argparse
import grp
import getpass
from textwrap import dedent
import re

sys.path.append(str(Path(__file__).resolve().parent))
from utils import (
    get_hostname,
    is_user_in_docker_group,
    get_architecture,
    download_file,
    check_port_occupied,
)

class ContainerInterface:
    """A helper class for managing Isaac Lab containers."""

    def __init__(
        self,
        work_dir: Path,
        custom_model_paths: List[str],
        alibaba_acr: bool,
        arm: bool,
        workspace_target: str = "/root/ws/workspace",
        gpu: bool = False
    ):
        self.arm64 = arm or (get_architecture() in ["aarch64", "arm64"])
        self.use_gpu = gpu
        self.work_dir = work_dir.resolve().expanduser()
        # set the context directory
        repo_root = Path(__file__).resolve().parent
        self.context_dir = repo_root.joinpath("resources")
        if self.arm64:
            self.composefile_dir = repo_root.joinpath(
                "docker-compose.arm64.yml"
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
            self.composefile_dir = repo_root.joinpath("docker-compose.yml")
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
                else:
                    self.tag = "deploy-v1.1-gpu"
            else:
                self.tag = "deploy-v1.1"
        self.repo_name_acr = "crpi-jq3nu6qbricb9zcb.cn-beijing.personal.cr.aliyuncs.com/zxh_in_bitac/drones"
        self.repo_name = "deathhorn/onboard_env"
        self.pull_from_acr = alibaba_acr
        if self.does_image_exist():
            self.image_id = self.get_image_id()
        self.container_name = f"{str(self.work_dir)}-{self.tag}"[1:].replace("/", "_")
        self.host_name = get_hostname()

        assert is_user_in_docker_group(), dedent(f"""
            The current user is not in the 'docker' group. Please add the user to the 'docker' group and restart the terminal:
            `sudo usermod -a -G docker {getpass.getuser()}`
        """)

        self.runtime_resources_dir = repo_root.joinpath("runtime_resources")
        self.mounted_volumes: List[Dict[str, Union[str, bool]]] = []
        self.mount_volume(source=self.work_dir, target=Path(workspace_target))
        self.mount_volume(source=Path("/tmp/.X11-unix"), target=Path("/tmp/.X11-unix"))
        self.mount_volume(source=Path("~/.Xauthority").expanduser(), target=Path("/root/.Xauthority"))
        self.mount_volume(source=self.work_dir.joinpath("ros_log"), target=Path("/root/.ros/log"))
        if not self.arm64:
            self.mount_volume(source=self.runtime_resources_dir.joinpath("px4_setup.bash"), target=Path("/root/ws/px4_setup.bash"), read_only=True)

        # keep the environment variables from the current environment
        self.environ = os.environ
        self.custom_model_paths = custom_model_paths

    @property
    def image_name(self) -> str:
        if self.pull_from_acr:
            return f"{self.repo_name_acr}:{self.tag}"
        else:
            return f"{self.repo_name}:{self.tag}"

    def get_image_id(self, image_name: Optional[str] = None) -> str:
        """Get the image ID of the Docker image.

        Returns:
            The image ID of the Docker image.
        """
        result = subprocess.run(
            ["docker", "images", "--format", "{{.ID}},{{.Repository}}:{{.Tag}}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        target_name = image_name or self.image_name
        for line in result.splitlines():
            id, name = line.split(",")
            if name == target_name:
                return id
        raise RuntimeError(f"Image '{target_name}' not found. Please pull or build the image first.")

    def add_custom_drone_model(
        self,
        model_path
    ):
        model_path = Path(model_path).expanduser().resolve()
        container_px4_path = Path("/root/ws/PX4-Autopilot")
        files = os.listdir(model_path)
        romfs_file = ""
        model_mounted = False
        airframe_mounted = False
        for file in files:
            file_path = model_path.joinpath(file).resolve()
            if os.path.isdir(file_path):
                model_mounted = True
                target = container_px4_path.joinpath("Tools/simulation/gazebo-classic/sitl_gazebo-classic/models").joinpath(file)
                self.mount_volume(source=file_path, target=target, type="bind", read_only=True)
                print(f"Mounted custom drone model directory: {file_path} to {target}")
            elif not file.endswith(".yaml"):
                airframe_mounted = True
                romfs_file = file
                target = container_px4_path.joinpath("ROMFS/px4fmu_common/init.d-posix/airframes").joinpath(file)
                self.mount_volume(source=file_path, target=target, type="bind", read_only=True)
                print(f"Mounted custom drone model file: {file_path} to {target}")
        assert model_mounted, "Model directory mounting failed. Please check the model directory."
        assert airframe_mounted, "Airframe file mounting failed. Please check the model Airframe file."
        self.model_cmake_list.insert(-2, f"\t{romfs_file}\n")
        source = self.runtime_resources_dir.joinpath("model_CMakeLists_mount.txt")
        with open(source, "w") as f: f.writelines(self.model_cmake_list)
        mount_sources = [str(mount["source"]) for mount in self.mounted_volumes]
        if all(str(source) != mount_source for mount_source in mount_sources):
            target = container_px4_path.joinpath("ROMFS/px4fmu_common/init.d-posix/airframes/CMakeLists.txt")
            self.mount_volume(source=source, target=target, type="bind", read_only=True)

    def mount_volume(
        self,
        source: Path,
        target: Path,
        type: str = "bind",
        read_only: bool = False,
    ):
        """Mount a volume to the container.

        Args:
            source: The source path on the host machine.
            target: The target path in the container.
            type: The type of mount. Defaults to "bind".
            read_only: Whether the mount is read-only. Defaults to False.
        """
        if not os.path.exists(source) and type == "bind":
            os.makedirs(source)
        self.mounted_volumes.append(
            {
                "source": str(source),
                "target": str(target),
                "type": type,
                "read_only": read_only,
            }
        )

    def mount_args(self):
        os.makedirs(self.work_dir.joinpath("ros_log"), exist_ok=True)
        # os.makedirs(self.dir.joinpath("ros_outputs"), exist_ok=True)
        mount_args = []
        for mount in self.mounted_volumes:
            mount_args.append("--mount")
            mount_args.append(f"type={mount['type']},source={mount['source']},target={mount['target']}")
            if mount["read_only"]:
                mount_args[-1] += ",readonly"
        return mount_args

    def get_running_container_name(self) -> Union[str, None]:
        """Check if the container is running.

        Returns:
            True if the container is running, otherwise False.
        """
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        names = [line.strip() for line in result.splitlines()]
        container_name = None
        for name in names:
            if self.container_name in name:
                container_name = name
                break
        return container_name

    def does_image_exist(self) -> bool:
        """Check if the Docker image exists.

        Returns:
            True if the image exists, otherwise False.
        """
        result = subprocess.run(
            ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        names = [line.strip() for line in result.splitlines()]
        return self.image_name in names

    def get_resources(self):
        """
        Download necessary resources to build the image if they do not exist.
        """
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
        command = [
            "docker",
            "compose",
            "--file",
            self.composefile_dir,
            "up",
            "--build",
            "--no-start"
        ]
        http_proxy = self.environ.get("http_proxy") or self.environ.get("HTTP_PROXY", "")
        https_proxy = self.environ.get("https_proxy") or self.environ.get("HTTPS_PROXY", "")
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
            print("[WARNING] No proxy environment variables found. Building without proxy. The build may stuck or fail if the network is restricted.")
        subprocess.run(command, check=True, cwd=Path(__file__).resolve().parent, env=env)
        # The amd64 compose file builds both the base and the GPU image.
        if self.arm64:
            tags = ["deploy-arm64-v1.1"]
        else:
            tags = ["deploy-v1.1", "deploy-v1.1-gpu"]
        for t in tags:
            built_image_name = f"{self.repo_name}:{t}"
            self.image_id = self.get_image_id(built_image_name)
            tag_command = ["docker", "tag", self.image_id, f"{self.repo_name_acr}:{t}"]
            subprocess.run(tag_command, check=True)

    def pull(self):
        if self.does_image_exist():
            print(f"[INFO] The image '{self.image_name}' already exists. No need to pull it again.")
            return
        command = ["docker", "pull", self.image_name]
        subprocess.run(command, check=True, capture_output=False, text=True)
        self.image_id = self.get_image_id()
        if self.pull_from_acr:
            tag_command = ["docker", "tag", self.image_id, f"{self.repo_name}:{self.tag}"]
            subprocess.run(tag_command, check=True)

    def start(self):
        if self.get_running_container_name() is None:
            if not self.does_image_exist():
                raise RuntimeError(f"The image '{self.image_name}' does not exist. Please pull or build it first by `python docker.py pull/build`.")
            else:
                ros_port = self._get_ros_ports()
                gazebo_port = self._get_gazebo_ports()
                container_name_with_port = f"{self.container_name}-ros{ros_port}-gazebo{gazebo_port}"
                print(f"[INFO] The image '{self.image_name}' already exists. Starting the container \"{container_name_with_port}\"")

            with open(self.runtime_resources_dir.joinpath("model_CMakeLists.txt"), "r") as f:
                self.model_cmake_list = f.readlines()

            for model_path in self.custom_model_paths:
                self.add_custom_drone_model(model_path)

            # expose the host NVIDIA GPU when the GPU image was selected
            gpu_args = ["--gpus", "all"] if self.use_gpu else []

            # start the container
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
                f"--env=TZ=:PRC", # set timezone to China Standard Time
                f"--env=DISPLAY={os.environ.get('DISPLAY', ':0')}",
                f"--env=ROS_HOSTNAME={self.host_name}",
                f"--env=ROS_MASTER_URI=http://{self.host_name}:{ros_port}/",
                f"--env=GAZEBO_MASTER_URI=http://{self.host_name}:{gazebo_port}", # there must be no trailing slash here
                "--privileged", # for USB ports access
                "--network=host",
                *gpu_args,
                self.image_id,
            ]
            subprocess.run(command, check=False)
        else:
            print(f"[INFO] The container '{self.get_running_container_name()}' is already running.")

    def enter(self):
        """Enter the running container by executing a bash shell.

        Raises:
            RuntimeError: If the container is not running.
        """
        running_container_name = self.get_running_container_name()
        if running_container_name is not None:
            print(f"[INFO] Entering the existing '{running_container_name}' container in a bash session...\n")
            subprocess.run([
                "docker",
                "exec",
                "--interactive",
                "--tty",
                f"--env=DISPLAY={os.environ.get('DISPLAY', ':0')}",
                running_container_name,
                "bash",
            ])
        else:
            raise RuntimeError(f"The container '{self.container_name}' is not running.")

    def stop(self):
        """Stop the running container using the Docker compose command.

        Raises:
            RuntimeError: If the container is not running.
        """
        running_container_name = self.get_running_container_name()
        if running_container_name is not None:
            print(f"[INFO] Stopping the launched docker container '{running_container_name}'...\n")
            subprocess.run(
                ["docker", "stop", running_container_name],
                check=False,
                env=self.environ,
            )
        else:
            raise RuntimeError(f"Can't stop container '{self.container_name}' as it is not running.")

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
        ros_ports = set()
        for line in result.splitlines():
            match = pattern.search(line)
            if match:
                ros_ports.add(int(match.group(1)))
        base_port = 11345
        while base_port in ros_ports or check_port_occupied(base_port):
            print(f"[WARNING] Port {base_port} is already occupied. Trying the next port...")
            base_port += 1
        print(f"[INFO] Using port {base_port} for Gazebo.")
        return base_port

def parse_cli_args() -> argparse.Namespace:
    """Parse command line arguments.

    This function creates a parser object and adds subparsers for each command. The function then parses the
    command line arguments and returns the parsed arguments.

    Returns:
        The parsed command line arguments.
    """
    parser = argparse.ArgumentParser(
        description="Utility for using Docker. Run `docker login --username=zxhomo crpi-jq3nu6qbricb9zcb.cn-beijing.personal.cr.aliyuncs.com` to login to the docker registry."
    )
    parser.set_defaults(
        dir=os.getcwd(),
        use_alibaba_acr=False,
        arm=False,
        custom_model_path=[],
    )

    # We have to create separate parent parsers for common options to our subparsers
    parent_parser = argparse.ArgumentParser(add_help=False)
    parent_parser.add_argument(
        "-d", "--dir",
        default=os.getcwd(),
        help=("The directory to be mounted in the container. "),
    )
    parent_parser.add_argument("-a", "--use_alibaba_acr", "--acr", action="store_true", help="Whether to pull from Alibaba ACR service or docker hub.")
    parent_parser.add_argument("--arm", action="store_true", help="Whether to build the arm64 version of the image.")
    parent_parser.add_argument("--gpu", action="store_true", help="Use the deploy-v1.1-gpu image variant and expose the host NVIDIA GPU (requires the nvidia container toolkit; falls back to deploy-v1.1 with a warning when unavailable).")
    parent_parser.add_argument("-c", "--custom_model_path", type=str, default=[], action="append", help="Path to a custom drone model directory.")

    # Actual command definition begins here
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("start", help="Pull the docker image and create the container in detached mode.", parents=[parent_parser])
    subparsers.add_parser("enter", help="Begin a new bash process within an existing container.", parents=[parent_parser])
    subparsers.add_parser("stop", help="Stop the docker container and remove it.", parents=[parent_parser])
    subparsers.add_parser("pull", help="Pull the docker image from the registry.", parents=[parent_parser])
    subparsers.add_parser("build", help="Build the docker image from the Dockerfile.", parents=[parent_parser])

    # parse the arguments to determine the command
    args = parser.parse_args()

    return args

def main(args: argparse.Namespace):
    """Main function for the Docker utility."""
    # check if docker is installed
    if not shutil.which("docker"):
        raise RuntimeError("Docker is not installed! Please install Docker following https://docs.docker.com/engine/install/ubuntu/ and try again.")

    # creating container interface
    ci = ContainerInterface(
        work_dir=Path(args.dir).expanduser(),
        custom_model_paths=args.custom_model_path,
        alibaba_acr=args.use_alibaba_acr,
        arm=args.arm,
        gpu=args.gpu,
    )

    if args.command is None:
        ci.start()
        ci.enter()
    elif args.command == "start": ci.start()
    elif args.command == "enter": ci.enter()
    elif args.command == "stop":  ci.stop()
    elif args.command == "pull":  ci.pull()
    elif args.command == "build": ci.build()
    else:
        raise RuntimeError(f"Invalid command provided: {args.command}. Please check the help message.")


if __name__ == "__main__":
    args_cli = parse_cli_args()
    main(args_cli)
