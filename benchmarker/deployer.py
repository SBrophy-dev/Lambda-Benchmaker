"""Package, deploy, update, and delete Lambda functions via boto3."""

from __future__ import annotations

import io
import json
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import boto3
from botocore.exceptions import ClientError


FUNCTION_PREFIX = "benchmarker-tmp-"

_TRUST_POLICY = json.dumps({
    "Version": "2012-10-17",
    "Statement": [{
        "Effect": "Allow",
        "Principal": {"Service": "lambda.amazonaws.com"},
        "Action": "sts:AssumeRole",
    }],
})

_BASIC_EXECUTION_POLICY = (
    "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
)


@dataclass
class DeployedFunction:
    function_name: str
    function_arn: str
    runtime: str
    role_arn: str
    role_owned: bool  # True if we created the role and should clean it up


class Deployer:
    def __init__(self, region: Optional[str] = None, role_arn: Optional[str] = None):
        session = boto3.session.Session(region_name=region)
        self._lambda = session.client("lambda")
        self._iam = session.client("iam")
        self._provided_role_arn = role_arn
        self._owned_roles: list[str] = []
        self._deployed: list[DeployedFunction] = []

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def package(self, source_path: Path) -> bytes:
        """Zip the source file in-memory and return the bytes."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(source_path, arcname=source_path.name)
        return buf.getvalue()

    def deploy(
        self,
        runtime: str,
        zip_bytes: bytes,
        handler_module: str,
        run_id: str,
    ) -> DeployedFunction:
        role_arn, role_owned = self._ensure_role()
        function_name = f"{FUNCTION_PREFIX}{run_id}-{runtime.replace('.', '')}"

        # Wait a moment for the role to propagate if we just created it
        if role_owned:
            self._wait_for_role(role_arn)

        try:
            resp = self._lambda.create_function(
                FunctionName=function_name,
                Runtime=runtime,
                Role=role_arn,
                Handler=f"{handler_module}.handler",
                Code={"ZipFile": zip_bytes},
                Timeout=30,
                MemorySize=128,
                Environment={"Variables": {"_BENCH_BUST": "0"}},
            )
        except ClientError as exc:
            raise RuntimeError(
                f"Failed to create function {function_name} ({runtime}): {exc}"
            ) from exc

        self._wait_for_active(function_name)

        deployed = DeployedFunction(
            function_name=function_name,
            function_arn=resp["FunctionArn"],
            runtime=runtime,
            role_arn=role_arn,
            role_owned=role_owned,
        )
        self._deployed.append(deployed)
        return deployed

    def update_memory(self, function_name: str, memory_mb: int) -> None:
        self._lambda.update_function_configuration(
            FunctionName=function_name,
            MemorySize=memory_mb,
        )
        self._wait_for_active(function_name)

    def bust_execution_environment(self, function_name: str, counter: int) -> None:
        """Update an env var to force Lambda to spin up a fresh execution environment."""
        self._lambda.update_function_configuration(
            FunctionName=function_name,
            Environment={"Variables": {"_BENCH_BUST": str(counter)}},
        )
        self._wait_for_active(function_name)

    def delete(self, function_name: str) -> None:
        try:
            self._lambda.delete_function(FunctionName=function_name)
        except ClientError:
            pass  # already gone

    def cleanup_all(self) -> None:
        """Delete every function (and IAM role) this deployer created."""
        for fn in self._deployed:
            self.delete(fn.function_name)

        seen_roles: set[str] = set()
        for fn in self._deployed:
            if fn.role_owned and fn.role_arn not in seen_roles:
                seen_roles.add(fn.role_arn)
                self._delete_role(fn.role_arn)

        self._deployed.clear()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ensure_role(self) -> tuple[str, bool]:
        if self._provided_role_arn:
            return self._provided_role_arn, False

        role_name = f"{FUNCTION_PREFIX}role"
        try:
            resp = self._iam.get_role(RoleName=role_name)
            return resp["Role"]["Arn"], False
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise

        resp = self._iam.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=_TRUST_POLICY,
            Description="Temporary role created by lambda-benchmarker",
        )
        self._iam.attach_role_policy(
            RoleName=role_name,
            PolicyArn=_BASIC_EXECUTION_POLICY,
        )
        return resp["Role"]["Arn"], True

    def _delete_role(self, role_arn: str) -> None:
        role_name = role_arn.split("/")[-1]
        try:
            self._iam.detach_role_policy(
                RoleName=role_name,
                PolicyArn=_BASIC_EXECUTION_POLICY,
            )
        except ClientError:
            pass
        try:
            self._iam.delete_role(RoleName=role_name)
        except ClientError:
            pass

    def _wait_for_active(self, function_name: str, timeout: int = 60) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            resp = self._lambda.get_function_configuration(FunctionName=function_name)
            state = resp.get("State", "")
            last_update = resp.get("LastUpdateStatus", "Successful")
            if state == "Active" and last_update in ("Successful", ""):
                return
            if state == "Failed":
                raise RuntimeError(
                    f"Function {function_name} entered Failed state: "
                    f"{resp.get('StateReasonCode', 'unknown')}"
                )
            time.sleep(2)
        raise TimeoutError(f"Function {function_name} did not become Active in {timeout}s")

    def _wait_for_role(self, role_arn: str, delay: int = 10) -> None:
        """IAM roles take a few seconds to propagate globally."""
        time.sleep(delay)
