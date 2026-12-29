#!/usr/bin/env bash
# ROS 2 Jazzy + Gazebo Harmonic + PX4 SITL v1.18.0 environment setup

if [ -f /opt/ros/jazzy/setup.bash ] && [ -z "${ROS_DISTRO:-}" ]; then
    # shellcheck disable=SC1091
    source /opt/ros/jazzy/setup.bash
fi

export PX4_DIR="${PX4_DIR:-/root/ws/PX4-Autopilot}"
export PX4_PATH="${PX4_PATH:-$PX4_DIR}"
export RMW_IMPLEMENTATION="${RMW_IMPLEMENTATION:-rmw_cyclonedds_cpp}"
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-0}"
export GZ_PARTITION="${GZ_PARTITION:-diffaero_ros2}"

_px4_add_path() {
    local var_name="$1"
    local entry="$2"
    [ -d "$entry" ] || return 0
    local cur="${!var_name:-}"
    case ":$cur:" in
        *":$entry:"*) ;;
        *)
            if [ -n "$cur" ]; then
                export "$var_name=$entry:$cur"
            else
                export "$var_name=$entry"
            fi
            ;;
    esac
}

_px4_add_path GZ_SIM_RESOURCE_PATH "$PX4_DIR/Tools/simulation/gz/models"
_px4_add_path GZ_SIM_RESOURCE_PATH "$PX4_DIR/Tools/simulation/gz/worlds"
_px4_add_path GZ_SIM_SYSTEM_PLUGIN_PATH "$PX4_DIR/build/px4_sitl_default/src/modules/simulation/gz_plugins"
_px4_add_path GZ_SIM_SYSTEM_PLUGIN_PATH "$PX4_DIR/Tools/simulation/gz/plugins"

if [ -d /root/ws/diffaero-deploy/install/uav_simulator/share/uav_simulator/worlds ]; then
    _px4_add_path GZ_SIM_RESOURCE_PATH /root/ws/diffaero-deploy/install/uav_simulator/share/uav_simulator/worlds
fi
if [ -d /root/ws/diffaero-deploy/install/uav_simulator/share/uav_simulator/models ]; then
    _px4_add_path GZ_SIM_RESOURCE_PATH /root/ws/diffaero-deploy/install/uav_simulator/share/uav_simulator/models
fi
if [ -d /root/ws/diffaero-deploy/install/uav_simulator/lib ]; then
    _px4_add_path GZ_SIM_SYSTEM_PLUGIN_PATH /root/ws/diffaero-deploy/install/uav_simulator/lib
fi

unset -f _px4_add_path
