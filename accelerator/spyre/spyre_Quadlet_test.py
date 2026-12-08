#!/usr/bin/env python

# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
#
# See LICENSE for more details.
# Copyright: 2026 IBM
# Authors: Sai Janani C (jananic@linux.ibm.com)
#          Abdul Haleem (abdhalee@linux.ibm.com)

import os
import pwd
import time
from avocado import Test
from avocado.utils import cpu, process
from avocado.utils.podman import (
    install_huggingface_cli,
    download_model_from_hf,
    validate_model_with_sha,
    wait_for_vllm_startup
)


class SpyreQuadletTests(Test):
    """
    Test suite for Spyre Quadlet container deployments.
    Tests various use cases: Entity Extraction, RAG, Embedding, and Reranker.
    """

    container_name = None
    service_name = None
    test_user = None

    @staticmethod
    def run_cmd_out(cmd, sudo=True):
        """Execute a command and return output."""
        return process.system_output(
            cmd, shell=True, ignore_status=True,
            sudo=sudo).decode("utf-8").strip()

    @staticmethod
    def pcie_to_vfio_num(pcie_id):
        """
        Map a PCIe ID to its vfio device number.

        Reads /sys/bus/pci/devices/<pcie_id>/vfio-dev/ which contains
        an entry like 'vfio1'; strips the 'vfio' prefix and returns '1'.
        Returns None if the mapping cannot be determined.
        """
        vfio_dev_path = f"/sys/bus/pci/devices/{pcie_id}/vfio-dev/"
        try:
            entries = os.listdir(vfio_dev_path)
            if not entries:
                return None
            return entries[0].replace("vfio", "")
        except OSError:
            return None

    def spyre_exists(self):
        """
        Check if VFIO Spyre devices exist and verify group ownership.

        :return: True if VFIO devices exist with correct spyre_group, False otherwise
        """
        if not os.path.exists('/dev/vfio'):
            return False
        files = os.listdir('/dev/vfio')
        has_numeric_device = any(file.isdigit() for file in files)
        if not has_numeric_device:
            return False
        if hasattr(self, 'spyre_group') and self.spyre_group:
            try:
                device_listing = process.system_output(
                    'ls -l /dev/vfio', shell=True, ignore_status=True,
                    sudo=True).decode("utf-8").strip()
                if self.spyre_group not in device_listing:
                    self.log.warning(
                        "VFIO devices exist but spyre_group '%s' not found in device listing",
                        self.spyre_group)
                    return False
                self.log.info(
                    "VFIO devices exist with correct spyre_group '%s'",
                    self.spyre_group)
            except Exception as ex:
                self.log.warning(
                    "Failed to verify device group ownership: %s", ex)
                return False
        return True

    def create_quadlet_file(self, use_case, aiu_ids, model_path, tp_size,
                            max_model_len, max_batch_size, memory, shm_size=None):
        """
        Create a quadlet .container file for the specified use case.

        :param use_case: Name of the use case (entity-extract, rag, embedding, reranker)
        :param aiu_ids: AIU PCIe device IDs
        :param model_path: Path to model inside container
        :param tp_size: Tensor parallel size
        :param max_model_len: Maximum model length
        :param max_batch_size: Maximum batch size
        :param memory: Memory limit
        :param shm_size: Shared memory size (optional)
        :return: Path to created quadlet file
        """
        # Create systemd user directory
        user_home = pwd.getpwnam(self.test_user).pw_dir
        systemd_dir = os.path.join(
            user_home, ".config", "containers", "systemd")

        self.log.info("Creating systemd directory: %s", systemd_dir)
        process.run(
            f"su - {self.test_user} -c 'mkdir -p {systemd_dir}'",
            sudo=True, shell=True)

        # Create quadlet file
        quadlet_file = os.path.join(systemd_dir, f"spyre-{use_case}.container")
        self.log.info("Creating quadlet file: %s", quadlet_file)

        is_37 = float(self.rhaiis_version) >= 3.7

        # Build quadlet content
        quadlet_content = f"""[Unit]
Description=Spyre {use_case.replace('-', ' ').title()}
After=network-online.target

[Container]
ContainerName=spyre-{use_case}
PublishPort={"127.0.0.1::8000" if is_37 else self.port_mapping}
Image={self.container_image}
LogDriver=k8s-file

"""

        if is_37:
            # RHAIIS 3.7: devices are selected by vfio number via SPYRE_DEVICES
            vfio_nums = []
            for pcie_id in aiu_ids.split():
                num = self.pcie_to_vfio_num(pcie_id)
                if num is None:
                    self.cancel(
                        f"Could not map PCIe ID '{pcie_id}' to a vfio device number")
                vfio_nums.append(num)
            spyre_devices = ",".join(vfio_nums)
            vllm_cmd = (
                f"vllm serve {model_path}"
                f" --max-model-len {max_model_len}"
                f" --max-num-seqs {max_batch_size}"
                f" --num-gpu-blocks-override 2049"
                f" -tp {tp_size}"
            )
            quadlet_content += f"""Environment=DTLOG_LEVEL=warning
Environment=SPYRE_DEVICES={spyre_devices}

PodmanArgs=--device={self.device}
PodmanArgs=--group-add=keep-groups
PodmanArgs=--security-opt=label=disable
PodmanArgs=--privileged
PodmanArgs=--pids-limit=0
PodmanArgs=--memory={memory}
PodmanArgs=--shm-size=2G

Volume={self.host_models_dir}:/models:ro

Exec=bash -l -c "{vllm_cmd}"
"""
        else:
            quadlet_content += f'Environment=AIU_PCIE_IDS="{aiu_ids}"\n'

            # Add RHAIIS version specific environment variable
            if self.rhaiis_version in ("3.3", "3.4"):
                quadlet_content += 'Environment=VLLM_SPYRE_USE_CB=1\n'

            quadlet_content += f"""
PodmanArgs=--device={self.device}
PodmanArgs=--userns={self.userns}
PodmanArgs=--group-add={self.group_add}
PodmanArgs=--security-opt={self.security_opt}
PodmanArgs=--pids-limit={self.pids_limit}
PodmanArgs=--memory={memory}
"""

            # Add shm-size if specified
            if shm_size:
                quadlet_content += f"PodmanArgs=--shm-size={shm_size}\n"

            quadlet_content += f"""
Volume={self.host_models_dir}:/models

Exec=--model {model_path} -tp {tp_size} --max-model-len {max_model_len} --max-num-seqs {max_batch_size}"""

            # Add version-specific VLLM argument for 3.3/3.4
            if self.rhaiis_version in ("3.3", "3.4"):
                quadlet_content += " --enable-prefix-caching"

            quadlet_content += "\n"

        quadlet_content += f"""

[Service]
Slice=spyre-{use_case}.slice
Restart=always
RestartSec=15

[Install]
WantedBy=default.target
"""

        # Write content to temp file with proper cleanup
        temp_file = f"/tmp/spyre-{use_case}.container"
        try:
            with open(temp_file, 'w') as f:
                f.write(quadlet_content)

            # Copy to user directory and set ownership
            process.run(f"cp {temp_file} {quadlet_file}",
                        sudo=True, shell=True)
            process.run(
                f"chown {self.test_user}:{self.test_user} {quadlet_file}",
                sudo=True, shell=True)

            self.log.info("Quadlet file content (%s):\n%s", quadlet_file, quadlet_content)
        finally:
            # Ensure temp file is always cleaned up
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except OSError as e:
                    self.log.warning(f"Failed to remove temp file: {e}")

        return quadlet_file

    def reload_systemd_daemon(self):
        """Reload systemd user daemon."""
        self.log.info("Reloading systemd user daemon")
        process.run(
            f"su - {self.test_user} -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user daemon-reload'",
            sudo=True, shell=True)

    def start_service(self, service_name):
        """
        Start a systemd user service.

        :param service_name: Name of the service to start
        :return: True if service started successfully, False otherwise
        """
        self.log.info("Starting service: %s", service_name)
        result = process.run(
            f"su - {self.test_user} -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user start {service_name}'",
            shell=True, sudo=True, ignore_status=True
        )
        return result.exit_status == 0

    def stop_service(self, service_name):
        """
        Stop a systemd user service.

        :param service_name: Name of the service to stop
        """
        self.log.info("Stopping service: %s", service_name)
        process.run(
            f"su - {self.test_user} -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user stop {service_name}'",
            sudo=True, shell=True)

    def check_container_running(self, container_name):
        """
        Check if a container is running.

        :param container_name: Name of the container
        :return: True if container is running, False otherwise
        """
        output = self.run_cmd_out(
            f"su - {self.test_user} -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) podman ps --filter name={container_name} --format {{{{.Names}}}}'",
            sudo=True
        )
        return container_name in output

    def get_service_logs(self, service_name):
        """
        Get systemd service logs.

        :param service_name: Name of the service
        :return: Service logs as string
        """
        return self.run_cmd_out(
            f"su - {self.test_user} -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) journalctl --user -xeu {service_name}'",
            sudo=True
        )

    def _load_use_case_params(self, use_case):
        """
        Load parameters for a specific use case from YAML.

        RAG uses all AIU PCIe IDs (multi-device); all other use cases
        (entity-extract, embedding, reranker) use only the first ID.

        :param use_case: Name of the use case
        :return: Dictionary of parameters
        """
        all_ids = self.params.get("AIU_PCIE_IDS", default="")
        model_path = self.params.get("VLLM_MODEL_PATH", default="")
        ids = all_ids.split()
        if use_case == "rag":
            aiu_ids = all_ids
        elif use_case == "entity-extract" and \
                "Mistral-Small-3.2-24B-Instruct-2506" in model_path:
            aiu_ids = " ".join(ids[:2])
        else:
            aiu_ids = ids[0]

        # For entity-extract, derive max_model_len/max_batch_size from RHAIIS version
        if use_case == "entity-extract":
            if float(self.rhaiis_version) >= 3.7:
                if "Mistral-Small-3.2-24B-Instruct-2506" in model_path or \
                   "Ministral-3-14b-Instruct-2512-BF16" in model_path:
                    max_model_len = "8192"
                else:
                    max_model_len = "4096"
                max_batch_size = "32"
            elif self.rhaiis_version in ("3.3", "3.4", "3.5"):
                max_model_len = "3072"
                max_batch_size = "16"
            elif self.rhaiis_version == "3.6":
                max_model_len = "4096"
                max_batch_size = "32"
        else:
            max_model_len = self.params.get("MAX_MODEL_LEN", default="")
            max_batch_size = self.params.get("MAX_BATCH_SIZE", default="")

        params = {
            'aiu_ids': aiu_ids,
            'model_path': self.params.get("VLLM_MODEL_PATH", default=""),
            'tp_size': self.params.get("AIU_WORLD_SIZE", default=""),
            'max_model_len': max_model_len,
            'max_batch_size': max_batch_size,
            'memory': self.params.get("MEMORY", default=""),
            'shm_size': self.params.get("SHM_SIZE", default=""),
        }

        return params

    def setUp(self):
        """Set up test environment."""
        self.test_user = self.params.get("USER", default="")

        # Skip full environment setup for remove_container
        if getattr(self, '_testMethodName', '') == 'test_remove_container':
            return

        if 'powerpc' not in cpu.get_arch():
            self.cancel("Supported only on IBM Power platform")
        with open('/proc/cpuinfo', 'r') as cpuinfo:
            if 'PowerNV' in cpuinfo.read():
                self.cancel("Not supported on the PowerNV platform")

        # Load parameters from YAML
        self.rhaiis_version = self.params.get("RHAIIS_VERSION", default="")
        if not self.rhaiis_version:
            self.cancel("Missing required parameters: RHAIIS_VERSION")

        self.spyre_group = self.params.get("SPYRE_GROUP", default="")
        self.host_models_dir = self.params.get(
            "HOST_MODELS_DIR", default="/opt/ibm/spyre/models/src")
        self.vllm_model_path = self.params.get("VLLM_MODEL_PATH", default="")
        self.hf_model_name = self.params.get("HF_MODEL_NAME", default="")

        # Container configuration
        container_url = self.params.get("CONTAINER_URL", default="")
        container_tag = self.params.get("CONTAINER_TAG", default="")
        if not container_url or not container_tag:
            self.cancel(
                "CONTAINER_URL and CONTAINER_TAG must be set in YAML"
            )
        self.container_image = f"{container_url}:{container_tag}"
        self.api_key = self.params.get("API_KEY", default="")
        self.device = self.params.get("DEVICE", default="/dev/vfio")
        self.pids_limit = self.params.get("PIDS_LIMIT", default="0")
        self.userns = self.params.get("USERNS", default="keep-id")
        self.group_add = self.params.get("GROUP_ADD", default="keep-groups")
        self.security_opt = self.params.get(
            "SECURITY_OPT", default="label=disable")
        self.port_mapping = self.params.get(
            "PORT_MAPPING", default="127.0.0.1:8000:8000")

        # Run servicereport commands (installation handled by spyre_Host_config.py)
        self.log.info("Running servicereport -r -p spyre")
        process.run("servicereport -r -p spyre", sudo=True, shell=True)
        self.log.info("Running servicereport -v -p spyre")
        res = self.run_cmd_out("servicereport -v -p spyre")
        if "FAIL" in res:
            self.cancel("Servicereport configuration failed")

        # Verify test user exists
        user_check = process.run(
            f"id -u {self.test_user} 2>/dev/null",
            shell=True, sudo=True, ignore_status=True
        )
        if user_check.exit_status != 0:
            self.cancel(f"Test user {self.test_user} does not exist")

        # Add test user to spyre group
        self.log.info("Adding %s to group %s",
                      self.test_user, self.spyre_group)
        process.run(
            f"usermod -aG {self.spyre_group} {self.test_user}",
            sudo=True, shell=True)

        self.log.info(
            "Restarting lingering user session for %s to pick up new group",
            self.test_user)
        process.run(
            f"loginctl terminate-user {self.test_user}",
            sudo=True, shell=True, ignore_status=True)
        time.sleep(2)
        process.run(
            f"loginctl enable-linger {self.test_user}",
            sudo=True, shell=True)

        # Verify user is in spyre group
        groups_output = self.run_cmd_out(f"groups {self.test_user}")
        if self.spyre_group not in groups_output:
            self.cancel(
                f"User {self.test_user} is not in {self.spyre_group} group")

        # Authenticate with container registry if API_KEY is provided
        if self.api_key:
            self.log.info("Authenticating with container registry")
            registry = self.container_image.split(
                '/')[0] if '/' in self.container_image else 'icr.io'
            login_result = process.run(
                f"su - {self.test_user} -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) "
                f"echo {self.api_key} | podman login {registry} --username iamapikey --password-stdin'",
                shell=True, sudo=True, ignore_status=True
            )
            if login_result.exit_status != 0:
                self.log.warning(
                    f"Failed to login to registry {registry}. "
                    "Container pull may fail if authentication is required."
                )
        else:
            self.log.info(
                "No API_KEY provided. Assuming image is already available locally "
                "or registry doesn't require authentication."
            )

        if self.host_models_dir:
            if not os.path.exists(self.host_models_dir):
                self.log.info("Creating HOST_MODELS_DIR: %s",
                              self.host_models_dir)
                try:
                    os.makedirs(self.host_models_dir, exist_ok=True)
                    self.log.info("Successfully created HOST_MODELS_DIR")
                except Exception as ex:
                    self.cancel(f"Failed to create HOST_MODELS_DIR: {ex}")

        self.log.info("Checking Hugging Face CLI installation...")
        if not install_huggingface_cli():
            self.cancel(
                "Failed to install Hugging Face CLI. Model download will fail.")

        if self.hf_model_name:
            model_name = os.path.basename(self.vllm_model_path)
            model_dir = os.path.join(self.host_models_dir, model_name)
            self.log.info("Checking if model exists: %s", model_dir)
            self.log.info("  Host path: %s", model_dir)
            self.log.info("  Container path: %s", self.vllm_model_path)
            model_exists = False
            if os.path.exists(model_dir) and os.path.isdir(model_dir):
                files = os.listdir(model_dir)
                required_files = ['config.json']
                has_required = all(
                    any(f.startswith(req.split('.')[0]) for f in files) for req in required_files)
                if files and has_required:
                    model_exists = True
                    self.log.info(
                        "Model directory exists with %d files", len(files))
                    self.log.info("Sample files: %s", ', '.join(files[:5]))

            if not model_exists:
                self.log.info(
                    "Downloading model from HuggingFace: %s", self.hf_model_name)
                self.log.info(
                    "This may take several minutes depending on model size...")
                download_success = download_model_from_hf(
                    hf_model_id=self.hf_model_name,
                    local_dir=self.host_models_dir,
                    model_name=model_name
                )
                if download_success:
                    self.log.info("Model download completed successfully")
                    self.log.info("Validating downloaded model...")
                    is_valid, messages = validate_model_with_sha(model_dir)
                    for msg in messages:
                        self.log.info("  %s", msg)
                    if is_valid:
                        self.log.info("Model validation PASSED")
                    else:
                        self.log.warning(
                            "Model validation FAILED - continuing anyway")
                    if os.path.exists(model_dir):
                        files = os.listdir(model_dir)
                        self.log.info(
                            "Model directory contains %d files", len(files))
                        self.log.info("Files: %s", ', '.join(files[:10]))
                    else:
                        self.cancel(
                            f"Model directory not found after download: {model_dir}")
                else:
                    self.cancel(
                        f"Failed to download model {self.hf_model_name}. Cannot proceed without model.")
            else:
                self.log.info("Model already exists: %s", model_dir)
                files = os.listdir(model_dir)
                self.log.info("Model directory contains %d files", len(files))
        else:
            # Verify models directory exists if no HF download
            if not os.path.exists(self.host_models_dir):
                self.cancel(
                    f"Models directory {self.host_models_dir} does not exist")

    def test_create_container(self):
        """
        Test case to create quadlet container and wait until VLLM is up.
        """
        use_case = self.params.get("USE_CASE", default="")
        if not use_case:
            self.cancel("USE_CASE parameter not specified in YAML")

        valid_use_cases = {"entity-extract", "rag", "embedding", "reranker"}
        if use_case not in valid_use_cases:
            self.cancel(f"Unknown use case: {use_case}")

        params = self._load_use_case_params(use_case)

        self.log.info("=== Testing create_container for %s ===",
                      use_case.upper())

        self.container_name = f"spyre-{use_case}"
        self.service_name = f"spyre-{use_case}.service"

        if not self.spyre_exists():
            self.fail(
                "VFIO Spyre devices not found or not properly configured")

        self.log.info("Creating quadlet file for user %s", self.test_user)
        quadlet_file = self.create_quadlet_file(
            use_case,
            params['aiu_ids'],
            params['model_path'],
            params['tp_size'],
            params['max_model_len'],
            params['max_batch_size'],
            params['memory'],
            params.get('shm_size')
        )
        self.log.info("Quadlet file created: %s", quadlet_file)

        self.log.info("Reloading systemd daemon")
        self.reload_systemd_daemon()

        self.log.info("Starting service %s", self.service_name)
        if not self.start_service(self.service_name):
            service_logs = self.get_service_logs(self.service_name)
            self.fail(
                f"Failed to start service {self.service_name}\nService logs:\n{service_logs}")

        self.log.info("Checking if container is created")
        time.sleep(5)  # Give container time to start

        if not self.check_container_running(self.container_name):
            service_logs = self.get_service_logs(self.service_name)
            self.fail(
                f"Container {self.container_name} was not created\nService logs:\n{service_logs}")

        self.log.info("Container %s is running", self.container_name)

        self.log.info("Monitoring container for VLLM startup")
        failure_checks = (
            [("fail", False)]
            if float(self.rhaiis_version) >= 3.7
            else [("VFIO", False), ("fail", False)]
        )
        startup_success = wait_for_vllm_startup(
            container_id=self.container_name,
            success_pattern="Application startup complete.",
            failure_pattern="BACKTRACE",
            additional_failure_checks=failure_checks,
            timeout=7200,
            check_interval=10,
            user=self.test_user,
            log=self.log,
            show_live_logs=True,
            live_log_lines=20
        )

        self.log.info("Collecting logs")
        service_logs = self.get_service_logs(self.service_name)
        self.log.info("Service logs:\n%s", service_logs)

        if not startup_success:
            self.fail(
                f"FAIL: {use_case.upper()} use case - VLLM did not start")

        self.log.info(
            "PASS: %s container created and VLLM startup completed successfully",
            use_case.upper())

    def test_remove_container(self):
        """
        Test case to stop service, remove container, and clean up quadlet and temporary files.
        """
        use_case = self.params.get("USE_CASE", default="")
        if not use_case:
            self.cancel("USE_CASE parameter not specified in YAML")

        self.container_name = f"spyre-{use_case}"
        self.service_name = f"spyre-{use_case}.service"

        self.log.info("=== Testing remove_container for %s ===",
                      use_case.upper())

        # Get final service logs if available
        try:
            service_logs = self.get_service_logs(self.service_name)
            if service_logs:
                self.log.info("Service logs:\n%s", service_logs)
        except Exception as ex:
            self.log.warning("Failed to get service logs: %s", ex)

        # Stop the service
        self.log.info("Stopping service: %s", self.service_name)
        self.stop_service(self.service_name)

        # Stop container explicitly as user
        self.log.info("Stopping container for user %s: %s", self.test_user, self.container_name)
        process.run(
            f"su - {self.test_user} -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) podman stop -t 10 {self.container_name}'",
            shell=True, sudo=True, ignore_status=True
        )

        # Force remove container as user
        self.log.info("Force removing container for user %s: %s", self.test_user, self.container_name)
        process.run(
            f"su - {self.test_user} -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) podman rm -f {self.container_name}'",
            shell=True, sudo=True, ignore_status=True
        )

        # Verify container is removed
        user_check = self.run_cmd_out(
            f"su - {self.test_user} -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) podman ps -a --filter name=^{self.container_name}$ --format \"{{{{.Names}}}}\"'"
        )
        if self.container_name in user_check.splitlines():
            self.fail(
                f"Container {self.container_name} still exists after removal attempt")
        else:
            self.log.info("Container %s successfully removed", self.container_name)

        # Remove quadlet file
        user_home = pwd.getpwnam(self.test_user).pw_dir
        quadlet_file = os.path.join(
            user_home, ".config", "containers", "systemd",
            f"spyre-{use_case}.container"
        )
        if os.path.exists(quadlet_file):
            self.log.info("Removing quadlet file: %s", quadlet_file)
            process.run(f"rm -f {quadlet_file}",
                        shell=True, sudo=True, ignore_status=True)

        # Remove any leftover temporary files
        temp_file = f"/tmp/spyre-{use_case}.container"
        if os.path.exists(temp_file):
            self.log.info("Removing temporary file: %s", temp_file)
            process.run(f"rm -f {temp_file}",
                        shell=True, sudo=True, ignore_status=True)

        # Reload systemd daemon to unload the service
        self.log.info("Reloading systemd daemon")
        process.run(
            f"su - {self.test_user} -c 'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user daemon-reload'",
            shell=True, sudo=True, ignore_status=True
        )

        self.log.info("PASS: %s container and associated files removed successfully",
                      use_case.upper())
