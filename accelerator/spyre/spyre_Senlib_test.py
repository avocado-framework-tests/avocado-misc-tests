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
# Authors: Sai Janani (jananic@linux.ibm.com)

import os
import shlex
import time
import subprocess
from threading import Thread, Event
from urllib.parse import urlparse, urlunparse
from avocado import Test
from avocado.utils import cpu, process
from avocado.utils.podman import (
    Podman,
    PodmanException,
    install_huggingface_cli,
    download_model_from_hf,
    validate_model_with_sha,
    wait_for_vllm_startup
)
from avocado.utils.software_manager.manager import SoftwareManager


class SenlibTests(Test):
    """
    Test IBM Senlib unit tests on Spyre AIU devices.
    Runs senlib test suites inside a containerized VLLM environment.
    """

    CONTAINER_ID_FILE = "/tmp/spyre_senlib_container_id.txt"
    _container_id = None
    _rpm_path = None
    _podman = None

    container_id = None
    podman = None
    setup_complete = False
    inference_thread = None
    stop_inference_event = None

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

    @staticmethod
    def _save_container_id():
        """Save container ID and downloaded RPM path for sharing between test processes."""
        try:
            with open(SenlibTests.CONTAINER_ID_FILE, 'w') as f:
                f.write(f"container_id={SenlibTests._container_id or ''}\n")
                f.write(f"rpm_path={SenlibTests._rpm_path or ''}\n")
        except Exception:
            pass

    @staticmethod
    def _load_container_id():
        """Load container ID and RPM path from file (shared between test processes)."""
        try:
            if os.path.exists(SenlibTests.CONTAINER_ID_FILE):
                with open(SenlibTests.CONTAINER_ID_FILE, 'r') as f:
                    for line in f:
                        if line.startswith('container_id='):
                            cid = line.split('=', 1)[1].strip()
                            if cid:
                                SenlibTests._container_id = cid
                        elif line.startswith('rpm_path='):
                            rpm = line.split('=', 1)[1].strip()
                            if rpm:
                                SenlibTests._rpm_path = rpm
        except Exception:
            pass

    def _is_container_running(self, cid):
        """Check if container with given ID is currently running."""
        if not cid:
            return False
        try:
            res = process.system_output(
                f"podman inspect -f '{{{{.State.Running}}}}' {cid}",
                shell=True, sudo=True, ignore_status=True
            ).decode("utf-8").strip()
            return res.lower() == "true"
        except Exception:
            return False

    def run_cmd(self, cmd):
        """Execute a command and fail test if it fails."""
        if process.system(cmd, sudo=True, shell=True):
            self.fail(f"Command failed: {cmd}")

    def run_cmd_out(self, cmd):
        """Execute a command and return output."""
        return process.system_output(
            cmd, shell=True, sudo=True).decode("utf-8").strip()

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
                    'ls -l /dev/vfio', shell=True,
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

    def run_inference(self):
        """Run inference in a loop until stop_inference is set."""
        prompts = [
            "write a sample python code for bubble sort",
            "explain the concept of recursion in programming",
            "what are the benefits of using design patterns",
            "describe how binary search works",
            "explain the difference between stack and queue"
        ]

        port = self.podman.get_container_port(self.container_id, port=8000)
        if port is None:
            self.log.error("Could not determine container port for inference")
            return

        self.log.info("Starting inference on port %s", port)
        prompt_index = 0

        while not self.stop_inference_event.is_set():
            try:
                prompt = prompts[prompt_index % len(prompts)]
                curl_cmd = [
                    "curl", "-s",
                    f"http://127.0.0.1:{port}/v1/chat/completions",
                    "-H", "Content-Type: application/json",
                    "-d", f'{{"model": "{self.vllm_model_path}", "prompt": "{prompt}", "max_tokens": 128, "temperature": 1}}'
                ]

                result = subprocess.run(
                    curl_cmd,
                    capture_output=True,
                    timeout=30
                )

                if result.returncode == 0:
                    self.log.debug(
                        "Inference request %d completed successfully", prompt_index)
                else:
                    self.log.debug("Inference request %d failed", prompt_index)

                prompt_index += 1
                time.sleep(5)

            except subprocess.TimeoutExpired:
                self.log.debug("Inference request timed out")
            except Exception as ex:
                self.log.debug("Inference error: %s", ex)
                time.sleep(5)

        self.log.info("Inference stopped")

    def start_inference(self):
        """Start inference in a separate thread."""
        if self.inference_thread and self.inference_thread.is_alive():
            self.log.warning("Inference thread already running")
            return

        self.stop_inference_event = Event()
        self.inference_thread = Thread(target=self.run_inference)
        self.inference_thread.daemon = True
        self.inference_thread.start()
        self.log.info("Inference thread started")
        time.sleep(2)

    def stop_inference(self):
        """Stop the inference thread."""
        if self.stop_inference_event:
            self.log.info("Stopping inference thread")
            self.stop_inference_event.set()

        if self.inference_thread and self.inference_thread.is_alive():
            self.inference_thread.join(timeout=10)
            if self.inference_thread.is_alive():
                self.log.debug(
                    "Inference thread did not stop gracefully (expected during cleanup)")
            else:
                self.log.info("Inference thread stopped")

    def run_senlib_test_suite(self, test_filter):
        """
        Run a senlib test suite inside the container using podman exec_command.

        :param test_filter: gtest filter string (e.g., "DoomFixture.*")
        :return: Tuple of (success, output)
        """
        try:
            self.log.info("Running senlib test suite: %s", test_filter)

            returncode, stdout, stderr = self.podman.exec_command(
                container_id=self.container_id,
                command=[
                    "sh", "-c", f"cd /opt/ibm/spyre/senlib/bin && ./senlib_unit_test --gtest_filter={test_filter}"],
                user="root"
            )

            output = stdout.decode() + stderr.decode()
            self.log.info("Test output:\n%s", output)

            if returncode != 0 and "PASSED" not in output and "SKIPPED" not in output:
                self.log.error(
                    "senlib_unit_test exited with code %d", returncode)
                return False, output

            if "FAILED" in output or "Failure" in output:
                self.log.error("Test suite %s has FAILED tests", test_filter)
                return False, output

            if "Passed" in output or "PASSED" in output:
                self.log.info("Test suite %s PASSED", test_filter)
                return True, output
            elif "Skipped" in output or "SKIPPED" in output:
                self.log.info("Test suite %s - all tests SKIPPED", test_filter)
                return True, output
            else:
                self.log.warning(
                    "Could not determine test result for %s", test_filter)
                return False, output

        except Exception as ex:
            self.log.error(
                "Exception while running test suite %s: %s", test_filter, ex)
            return False, str(ex)

    def setUp(self):
        """Set up test environment and initialize Podman."""
        if "powerpc" not in cpu.get_arch():
            self.cancel("supported only on Power platform")
        with open('/proc/cpuinfo', 'r') as cpuinfo:
            if 'PowerNV' in cpuinfo.read():
                self.cancel(
                    "senlib tests: not supported on the PowerNV platform")

        curr_user = self.run_cmd_out('whoami')
        if 'root' not in curr_user:
            self.cancel("Please login as root user and continue")

        smm = SoftwareManager()
        for package in ['podman', 'curl']:
            if not smm.check_installed(package) and not smm.install(package):
                self.cancel(
                    f"Failed to install {package} required for this test.")

        # Load container ID from previous tests (if any)
        SenlibTests._load_container_id()

        self.vllm_model_path = self.params.get("VLLM_MODEL_PATH", default="")
        try:
            self.podman = Podman()
            SenlibTests._podman = self.podman
        except PodmanException as ex:
            self.cancel(f"Failed to initialize Podman: {ex}")

        # Check if container is already running and can be reused
        if SenlibTests._container_id and self._is_container_running(SenlibTests._container_id):
            self.container_id = SenlibTests._container_id
            self.log.info("Reusing existing VLLM container: %s", self.container_id)
            self.start_inference()
            self.setup_complete = True
            return

        # Get parameters from YAML
        self.rhaiis_version = self.params.get("RHAIIS_VERSION", default="")
        self.senlib_rpm_path = self.params.get("SENLIB_RPM_PATH", default="")
        self.jfrog_user = self.params.get("JFROG_USERID", default="")
        self.jfrog_token = self.params.get("JFROG_TOKEN", default="")
        self.spyre_group = self.params.get("SPYRE_GROUP", default="")
        all_ids = self.params.get("AIU_PCIE_IDS", default="")
        ids = all_ids.split()
        self.aiu_pcie_ids = ids[0] if ids else ""
        self.host_models_dir = self.params.get("HOST_MODELS_DIR", default="")
        self.aiu_world_size = self.params.get("AIU_WORLD_SIZE", default="")
        self.memory = self.params.get("MEMORY", default="")
        self.shm_size = self.params.get("SHM_SIZE", default="")
        self.container_url = self.params.get("CONTAINER_URL", default="")
        self.container_tag = self.params.get("CONTAINER_TAG", default="")
        self.api_key = self.params.get("API_KEY", default="")
        self.device = self.params.get("DEVICE", default="/dev/vfio")
        self.userns = self.params.get("USERNS", default="keep-id")
        self.group_add = self.params.get("GROUP_ADD", default="keep-groups")
        self.security_opt = self.params.get(
            "SECURITY_OPT", default="label=disable")
        self.log_driver = self.params.get("LOG_DRIVER", default="k8s-file")
        self.pids_limit = self.params.get("PIDS_LIMIT", default="0")
        self.port_mapping = self.params.get(
            "PORT_MAPPING", default="127.0.0.1:8000:8000")
        self.hf_model_name = self.params.get("HF_MODEL_NAME", default="")

        # Validate required parameters
        required_params = {
            "RHAIIS_VERSION": self.rhaiis_version,
            "AIU_PCIE_IDS": self.aiu_pcie_ids,
            "CONTAINER_URL": self.container_url,
            "CONTAINER_TAG": self.container_tag,
        }
        # RHAIIS 3.7 image ships with senlib pre-installed, so no RPM is needed
        if not self.rhaiis_version or float(self.rhaiis_version) < 3.7:
            required_params["SENLIB_RPM_PATH"] = self.senlib_rpm_path
        missing = [p for p, v in required_params.items() if not v]
        if missing:
            self.cancel(f"Missing required parameters: {', '.join(missing)}")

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

        if float(self.rhaiis_version) >= 3.7:
            self.log.info(
                "RHAIIS 3.7: senlib is pre-installed in the image, "
                "skipping RPM download")
            self.senlib_rpm_path = ""
        else:
            # Download RPM from JFrog Artifactory
            if not self.jfrog_user or not self.jfrog_token:
                self.cancel(
                    "JFROG_USER and JFROG_TOKEN are required to pull the RPM from Artifactory"
                )

            # Parse Artifactory URL and relative path
            parsed_url = urlparse(self.senlib_rpm_path)
            if "/artifactory/" in parsed_url.path:
                # Safely split path to extract relative path
                _, relative_path = parsed_url.path.split("/artifactory/", 1)

                # Canonical reconstruction of base URL (scheme + netloc)
                url = urlunparse(
                    (parsed_url.scheme, parsed_url.netloc, "", "", "", ""))
                artifactory_url = f"{url}/artifactory"
            else:
                self.cancel(
                    f"Could not parse Artifactory URL and relative path from SENLIB_RPM_PATH: {self.senlib_rpm_path}"
                )

            # Check and install JFrog CLI on host if not installed
            if process.system("command -v jf", shell=True, ignore_status=True) != 0:
                self.log.info("JFrog CLI (jf) not found. Installing...")
                self.run_cmd("curl -fL https://install-cli.jfrog.io | sh")

            # Configure JFrog CLI
            self.log.info("Configuring JFrog CLI")
            jf_config_cmd = (
                f"jf config add myserver "
                f"--url {url} "
                f"--artifactory-url {artifactory_url} "
                f"--user '{self.jfrog_user}' "
                f"--access-token '{self.jfrog_token}' "
                f"--interactive=false "
                f"--overwrite"
            )
            self.run_cmd(jf_config_cmd)

            # Download the RPM
            self.log.info("Downloading RPM from Artifactory to /tmp/")
            jf_dl_cmd = (
                f"jf rt dl "
                f'"{relative_path}" '
                f"/tmp/ "
                f"--server-id myserver --flat"
            )
            self.run_cmd(jf_dl_cmd)

            # Update senlib_rpm_path to the downloaded path
            filename = os.path.basename(relative_path)
            self.senlib_rpm_path = os.path.join("/tmp", filename)

            # Check if RPM file exists
            if not os.path.exists(self.senlib_rpm_path):
                self.cancel(
                    f"SENLIB_RPM_PATH does not exist: {self.senlib_rpm_path}")
            SenlibTests._rpm_path = self.senlib_rpm_path

        # Podman utility is initialized
        self.log.info("Podman utility ready")

        # Login to registry if API key provided
        if self.api_key and self.container_url:
            try:
                registry = self.container_url.split('/')[0]
                self.log.info("Logging in to registry: %s", registry)
                self.podman.login(registry=registry, api_key=self.api_key)
                self.log.info("Successfully logged in to registry")
            except PodmanException as ex:
                self.cancel(f"Failed to login to registry: {ex}")

        # Run servicereport commands
        self.log.info("Running servicereport -r -p spyre")
        self.run_cmd("servicereport -r -p spyre")

        self.log.info("Running servicereport -v -p spyre")
        res = self.run_cmd_out("servicereport -v -p spyre")
        if "FAIL" in res:
            self.cancel("Servicereport configuration failed!")

        # Check if Spyre devices exist
        if not self.spyre_exists():
            self.cancel(
                "Spyre VFIO devices not found or not properly configured")

        # Pull container image
        image = f"{self.container_url}:{self.container_tag}"
        try:
            self.log.info("Pulling container image: %s", image)
            self.podman.pull(image)
            self.log.info("Successfully pulled container image")
        except PodmanException as ex:
            self.cancel("Failed to pull container image: %s", ex)

        # Create container once for all tests
        self.log.info("Creating VLLM container for senlib tests")
        container_name = "spyre-senlib-test"

        # Clean up any existing container
        self.run_cmd(f"podman rm -f {container_name} 2>/dev/null || true")

        if float(self.rhaiis_version) >= 3.7:
            self.shm_size = "2G"
            image = f"{self.container_url}:{self.container_tag}"
            if "Mistral-Small-3.2-24B-Instruct-2506" in self.vllm_model_path or \
               "Ministral-3-14b-Instruct-2512-BF16" in self.vllm_model_path:
                max_model_len = "8192"
            else:
                max_model_len = "4096"
            pcie_id = self.aiu_pcie_ids.split()[0] if self.aiu_pcie_ids else ""
            spyre_device = self.pcie_to_vfio_num(pcie_id)
            if spyre_device is None:
                self.cancel(f"Could not map PCIe ID '{pcie_id}' to a vfio device number")
            vllm_cmd = (
                f"vllm serve {self.vllm_model_path}"
                f" --max-model-len {max_model_len}"
                f" --max-num-seqs 32"
                f" --num-gpu-blocks-override 2049"
                f" -tp 1"
            )
            podman_cmd = (
                f"podman run"
                f" --security-opt label=disable"
                f" --group-add=keep-groups"
                f" -d"
                f" --name {container_name}"
                f" --device={self.device}"
                f" -v {self.host_models_dir}:/models:ro"
                f" -e DTLOG_LEVEL=warning"
                f" -e SPYRE_DEVICES='{spyre_device}'"
                f" -p 127.0.0.1::8000"
                f" --pids-limit 0"
                f" --privileged"
                f" --memory {self.memory}"
                f" --shm-size {self.shm_size}"
                f" {image}"
                f" bash -l -c '{vllm_cmd}'"
            )
            self.log.info("=== Senlib Container Test Configuration ===")
            self.log.info("RHAIIS Version: %s", self.rhaiis_version)
            self.log.info("Model Path: %s", self.vllm_model_path)
            self.log.info("HuggingFace Model: %s", self.hf_model_name)
            self.log.info("AIU IDs: %s", self.aiu_pcie_ids)
            self.log.info("Image: %s", image)
            self.log.info("Container name: %s", container_name)
            self.log.info("Full podman command: %s", podman_cmd)
            # Start in a fresh login session so current group membership
            # (spyre group) is applied and VFIO devices are accessible
            result = process.run(f"su - root -c {shlex.quote(podman_cmd)}",
                                 shell=True)
            if result.exit_status != 0:
                self.cancel(f"Container creation failed: {result.stderr_text}")
            container_id = result.stdout_text.strip()
            if not container_id or len(container_id) < 12:
                self.cancel(
                    f"Failed to extract container ID from output: {result.stdout_text}")
            self.container_id = container_id
            self.log.info("Container created successfully: %s", container_id)
        else:
            # Build podman run command
            podman_options = [
                "-d",
                "-it",
                "--name", container_name,
                f"--device={self.device}",
                "-v", f"{self.host_models_dir}:/models",
                "-e", f"AIU_PCIE_IDS={self.aiu_pcie_ids}",
            ]

            # Add RHAIIS version specific parameters
            if self.rhaiis_version in ("3.3", "3.4"):
                podman_options.extend(["-e", "VLLM_SPYRE_USE_CB=1"])
                max_model_len = "3072"
                max_batch_size = "16"
            elif self.rhaiis_version == "3.5":
                max_model_len = "3072"
                max_batch_size = "16"
            elif self.rhaiis_version == "3.6":
                max_model_len = "4096"
                max_batch_size = "32"

            # Continue with podman options
            podman_options.extend([
                f"--userns={self.userns}",
                f"--group-add={self.group_add}",
                f"--security-opt={self.security_opt}",
                f"--log-driver={self.log_driver}",
                f"--pids-limit={self.pids_limit}",
                f"--memory={self.memory}",
                f"--shm-size={self.shm_size}",
                "-p", self.port_mapping,
            ])

            podman_options.append(f"{self.container_url}:{self.container_tag}")
            podman_options.extend([
                "--model", self.vllm_model_path,
                "-tp", str(self.aiu_world_size),
                f"--max-model-len={max_model_len}",
                f"--max-num-seqs={max_batch_size}",
            ])

            # Add version-specific VLLM argument for 3.3/3.4
            if self.rhaiis_version in ("3.3", "3.4"):
                podman_options.append("--enable-prefix-caching")

            self.log.info("Full podman command: podman run %s",
                          " ".join(podman_options))

            # Create container
            try:
                returncode, stdout, stderr = self.podman.run(
                    podman_options=podman_options,
                    user="root")
                if returncode != 0:
                    self.log.error("stderr: %s", stderr.decode() if stderr else "")
                    self.cancel("Container creation failed")

                container_id = stdout.decode().strip() if stdout else None
                if not container_id or len(container_id) < 12:
                    self.cancel(
                        f"Failed to extract container ID from output: {stdout}")

                self.container_id = container_id
                self.log.info("Container created successfully: %s", container_id)
            except PodmanException as ex:
                self.cancel(f"Failed to create container: {ex}")

        # Wait for VLLM to start
        self.log.info("Waiting for VLLM to start...")
        failure_checks = (
            [("fail", False)]
            if float(self.rhaiis_version) >= 3.7
            else [("VFIO", False), ("fail", False)]
        )
        if not wait_for_vllm_startup(
            container_id=container_id,
            success_pattern="Application startup complete.",
            failure_pattern="BACKTRACE",
            additional_failure_checks=failure_checks,
            timeout=7200,
            check_interval=10,
            user=None,
            log=self.log,
            show_live_logs=True,
            live_log_lines=20
        ):
            self.log.error("VLLM failed to start within timeout")
            self.cancel("VLLM startup failed")

        if float(self.rhaiis_version) >= 3.7:
            self.log.info(
                "RHAIIS 3.7: senlib is pre-installed in the container, "
                "skipping RPM copy and install")
        else:
            # Copy RPM to container
            rpm_filename = os.path.basename(self.senlib_rpm_path)
            self.log.info("Copying RPM to container: %s", rpm_filename)
            try:
                self.podman.copy_to_container(
                    container_id=self.container_id,
                    src=self.senlib_rpm_path,
                    dst=f"/tmp/{rpm_filename}"
                )
                self.log.info("RPM copied successfully")
            except PodmanException as ex:
                self.cancel(f"Failed to copy RPM to container: {ex}")

            # Install RPM in container
            self.log.info("Installing RPM in container as root")
            try:
                returncode, stdout, stderr = self.podman.exec_command(
                    container_id=self.container_id,
                    command=["rpm", "-ivh", f"/tmp/{rpm_filename}"],
                    user="root"  # Run as root inside container
                )

                if returncode != 0:
                    self.log.error("RPM installation failed")
                    self.log.error("stdout: %s", stdout.decode())
                    self.log.error("stderr: %s", stderr.decode())
                    self.cancel("Failed to install RPM in container")

                self.log.info("RPM installed successfully")
                self.log.info("Installation output: %s", stdout.decode())
            except PodmanException as ex:
                self.cancel(f"Failed to install RPM: {ex}")

        # Save container ID for reuse across test cases
        SenlibTests._container_id = self.container_id
        SenlibTests._save_container_id()

        # Start inference
        self.log.info("Starting inference in background")
        self.start_inference()
        self.setup_complete = True

    def test_doom_fixture(self):
        """Test DoomFixture test suite from senlib."""
        self.log.info("=== Test: DoomFixture Test Suite ===")
        success, output = self.run_senlib_test_suite("DoomFixture.*")
        if not success:
            self.log.error("DoomFixture test suite output:\n%s", output)
            self.fail("DoomFixture test suite failed - see logs for details")
        self.log.info("PASS: DoomFixture test suite completed successfully")

    def test_alloc_fixture(self):
        """Test AllocFixture test suite from senlib."""
        self.log.info("=== Test: AllocFixture Test Suite ===")
        success, output = self.run_senlib_test_suite("AllocFixture.*")
        if not success:
            self.log.error("AllocFixture test suite output:\n%s", output)
            self.fail("AllocFixture test suite failed - see logs for details")
        self.log.info("PASS: AllocFixture test suite completed successfully")

    def test_job_queue_fixture(self):
        """Test JobQueueFixture test suite from senlib."""
        self.log.info("=== Test: JobQueueFixture Test Suite ===")
        success, output = self.run_senlib_test_suite("JobQueueFixture.*")
        if not success:
            self.log.error("JobQueueFixture test suite output:\n%s", output)
            self.fail("JobQueueFixture test suite failed - see logs for details")
        self.log.info(
            "PASS: JobQueueFixture test suite completed successfully")

    def test_lrg_pf1_vf1(self):
        """Test LrgPF1VF1 test suite from senlib."""
        self.log.info("=== Test: LrgPF1VF1 Test Suite ===")
        success, output = self.run_senlib_test_suite("LrgPF1VF1.*")
        if not success:
            self.log.error("LrgPF1VF1 test suite output:\n%s", output)
            self.fail("LrgPF1VF1 test suite failed - see logs for details")
        self.log.info("PASS: LrgPF1VF1 test suite completed successfully")

    def test_med_pf1_vf0(self):
        """Test MedPF1VF0 test suite from senlib."""
        self.log.info("=== Test: MedPF1VF0 Test Suite ===")
        success, output = self.run_senlib_test_suite("MedPF1VF0.*")
        if not success:
            self.log.info("MedPF1VF0 test suite output:\n%s", output)
            self.cancel(
                "MedPF1VF0 test suite failed (expected)")
        self.log.info("PASS: MedPF1VF0 test suite completed successfully")

    def tearDown(self):
        """
        Clean up: stop inference; remove the shared container only after the
        last test, or if setUp failed after the container was created.
        A failing test suite does not remove the container, so the remaining
        tests keep reusing it.
        """
        # Stop inference thread
        self.stop_inference()

        test_name = self._testMethodName
        last_test = (test_name == "test_med_pf1_vf0")
        setup_failed = not self.setup_complete

        if last_test or setup_failed:
            cid = SenlibTests._container_id or self.container_id
            if cid:
                self.log.info("Cleaning up container: %s", cid)
                try:
                    self.log.info(
                        "=== Cleanup: Retrieving Final Container Logs ===")
                    try:
                        if self.podman:
                            log_file = self.podman.save_container_logs(
                                cid, self.workdir, test_name="senlib_tests")
                            if log_file:
                                self.log.info("Container logs saved to: %s", log_file)
                    except Exception as log_ex:
                        self.log.warning("Failed to save final logs: %s", log_ex)

                    process.system(f"podman rm -f {cid} 2>/dev/null || true", sudo=True, shell=True, ignore_status=True)
                    SenlibTests._container_id = None
                    if os.path.exists(SenlibTests.CONTAINER_ID_FILE):
                        try:
                            os.remove(SenlibTests.CONTAINER_ID_FILE)
                        except Exception:
                            pass
                    self.log.info("Container cleanup completed")
                except Exception as ex:
                    self.log.warning("Failed to cleanup container: %s", ex)

            rpm_path = SenlibTests._rpm_path or getattr(
                self, 'senlib_rpm_path', "")
            if rpm_path and rpm_path.startswith('/tmp/') and os.path.exists(rpm_path):
                self.log.info("Removing downloaded RPM: %s", rpm_path)
                try:
                    os.remove(rpm_path)
                except Exception as ex:
                    self.log.warning(
                        "Failed to remove downloaded RPM %s: %s", rpm_path, ex)
            SenlibTests._rpm_path = None
