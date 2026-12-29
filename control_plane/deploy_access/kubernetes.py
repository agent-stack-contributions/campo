"""Kubernetes deployment adapter, built on `kubectl`.

An environment is a namespace and a target is a Deployment in it. `kubectl auth can-i`
sends a SelfSubjectAccessReview, which asks the access rules without changing anything.
It doesn't run admission webhooks, so the real deploy can still be refused.
"""

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from control_plane.deploy_access.protocol import Answer, Check, ProviderError

# Long enough for a slow API server; a silent one must not stall the agent's run.
TIMEOUT_SECONDS = 30
RESOURCE = "deployments.apps"
# Kubernetes object names. Also stops a name from being read as a kubectl option.
NAME = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?")
IMAGE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?=[A-Za-z0-9][A-Za-z0-9._:/@-]*")
# "read" and "deploy" map to access-rule verbs. Kubernetes doesn't build anything.
VERBS = {"read": "get", "deploy": "patch"}
# How a refusal reads. `kubectl set image` wraps patch errors and drops the usual
# "(Forbidden)", leaving only the API server's message.
REFUSED = re.compile(
    r"\(Forbidden\)| is forbidden: "
    r'|admission webhook "[^"]*" denied the request'
    r"|ValidatingAdmissionPolicy '[^']*' .*denied request"
)
# The access rules' own refusal, as opposed to an admission refusal.
ACCESS_RULE = re.compile(r' is forbidden: User "[^"]*" cannot (get|patch) resource ')


def _name(value: str, label: str) -> str:
    if not NAME.fullmatch(value):
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def _failure(capability: str, error: str, missing: str | None) -> Check:
    answer = Answer.DENIED if REFUSED.search(error) else Answer.UNKNOWN
    return Check(capability, answer, error, missing)


class Kubernetes:
    def __init__(
        self,
        kubeconfig: Path | None = None,
        context: str | None = None,
        kubectl: str = "kubectl",
    ) -> None:
        """Use only the named kubeconfig, or else the pod's own service account.

        kubectl's usual fallbacks (`KUBECONFIG`, `~/.kube/config`) often hold a
        person's administrator login, so neither is ever used.
        """
        self.environ = dict(os.environ)
        self.command = [kubectl]
        if kubeconfig is not None:
            if not kubeconfig.is_file():
                raise ValueError(f"no kubeconfig file at {kubeconfig}")
            self.command.append(f"--kubeconfig={kubeconfig.resolve()}")
        elif self.environ.get("KUBERNETES_SERVICE_HOST"):
            self.environ["KUBECONFIG"] = os.devnull
        else:
            raise ValueError(
                "no workload identity: pass --kubeconfig, or run in a pod with a "
                "service account"
            )
        if context:
            self.command.append(f"--context={context}")

    def _run(self, *args: str) -> tuple[int | None, str, str]:
        """Return (exit code, stdout, stderr). No exit code means no answer."""
        try:
            done = subprocess.run(  # noqa: S603 -- argument list, validated names
                [*self.command, *args],
                capture_output=True,
                text=True,
                timeout=TIMEOUT_SECONDS,
                env=self.environ,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return None, "", str(error)
        return done.returncode, done.stdout.strip(), done.stderr.strip()

    def _json(self, missing: str, *args: str) -> dict[str, Any]:
        code, out, err = self._run(*args, "-o", "json")
        if code == 0:
            try:
                value = json.loads(out)
            except ValueError:
                value = None
            if isinstance(value, dict):
                return value
            err = "kubectl returned something other than a JSON object"
        # Only a refusal shows that a permission is what's missing.
        raise ProviderError(
            _failure("read", err, missing if REFUSED.search(err) else None)
        )

    def identity(self) -> str | None:
        try:
            review = self._json("self subject review", "auth", "whoami")
            return str(review["status"]["userInfo"]["username"])
        except (ProviderError, KeyError, TypeError):
            return None

    def list_targets(self, environment: str) -> list[str]:
        namespace = _name(environment, "environment")
        listing = self._json(
            f"list {RESOURCE} in namespace {namespace}",
            *("get", RESOURCE, f"--namespace={namespace}"),
        )
        return sorted(item["metadata"]["name"] for item in listing["items"])

    def check(self, environment: str, target: str, capability: str) -> Check:
        namespace = _name(environment, "environment")
        resource = f"{RESOURCE}/{_name(target, 'target')}"
        verb = VERBS.get(capability)
        if verb is None:
            return Check(
                capability,
                Answer.UNKNOWN,
                f"Kubernetes has no {capability} permission to ask about",
            )
        code, out, err = self._run(
            "auth", "can-i", verb, resource, f"--namespace={namespace}"
        )
        if code == 0 and out == "yes":
            return Check(capability, Answer.ALLOWED, out)
        # "no" may carry a reason: "no - <reason>".
        if code == 1 and out.split()[:1] == ["no"]:
            missing = f"{verb} {resource} in namespace {namespace}"
            return Check(capability, Answer.DENIED, out, missing)
        return Check(capability, Answer.UNKNOWN, err or out)

    def hold(self, environment: str, target: str) -> str | None:
        """Treat a paused rollout, Kubernetes' own hold, as a person saying stop."""
        namespace = _name(environment, "environment")
        resource = f"{RESOURCE}/{_name(target, 'target')}"
        found = self._json(
            f"get {resource} in namespace {namespace}",
            *("get", resource, f"--namespace={namespace}"),
        )
        if found.get("spec", {}).get("paused"):
            return f"rollout of {resource} in namespace {namespace} is paused"
        return None

    def deploy(self, environment: str, target: str, images: list[str]) -> Check:
        namespace = _name(environment, "environment")
        resource = f"{RESOURCE}/{_name(target, 'target')}"
        if not images or not all(IMAGE.fullmatch(image) for image in images):
            raise ValueError("each image must look like container=registry/name:tag")
        code, out, err = self._run(
            "set", "image", resource, *images, f"--namespace={namespace}"
        )
        if code == 0:
            return Check("deploy", Answer.ALLOWED, out)
        # Only an explicit refusal proves nothing changed. `can-i` has just confirmed
        # the permission, so name one only if the access rules now say otherwise.
        error = err or out
        rule = ACCESS_RULE.search(error)
        missing = f"{rule[1]} {resource} in namespace {namespace}" if rule else None
        return _failure("deploy", error, missing)
