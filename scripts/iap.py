#!/usr/bin/env python
"""
Manage Identity-Aware Proxy (IAP) access to the Cloud Run app.

Enabling IAP itself is a one-time manual step in the GCP console (see
doc/iap.md). Once it is on, this script manages which users may pass through
it by granting/revoking the "IAP-secured Web App User" role
(roles/iap.httpsResourceAccessor) on the Cloud Run IAP resource.

Students are read from data.gi/students.txt, one per line in the form
"<owner-name> [email]" (blank lines and lines starting with # are ignored;
the owner name is used by scripts/machines.py, the email by this script).
That file is git-ignored on purpose: this repository is public and student
emails are private data.
"""

import argparse
import os
import sys
import typing
from collections.abc import Callable
from typing import Any

import google.auth
import google.auth.exceptions
from google.cloud import datastore
from googleapiclient import discovery
from googleapiclient.errors import HttpError

# Always read the students from data.gi/students.txt at the repo root.
STUDENTS_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data.gi",
    "students.txt",
)


def read_students() -> list[tuple[str, str | None]]:
    """
    Reads the students file and returns a list of (owner, email) pairs,
    where email is None when a line has only the owner name. Blank lines and
    lines starting with # are ignored.
    """
    if not os.path.exists(STUDENTS_FILE):
        sys.exit(
            f"Missing {STUDENTS_FILE}\n"
            "Create it with one student per line: <owner-name> [email]\n"
            "(see the show-input-sample command). It is git-ignored and stays\n"
            "out of the public repository."
        )
    students = []
    with open(STUDENTS_FILE, encoding="utf-8") as stream:
        for raw_line in stream:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            students.append((parts[0], parts[1] if len(parts) > 1 else None))
    return students


# The role IAP checks before letting a user through to the app.
ROLE = "roles/iap.httpsResourceAccessor"

# Where the app is deployed. Keep in sync with gcp_service/gcp_region in .gcp.conf.
SERVICE = "machines"
REGION = "us-central1"


def require_default_account(credentials: Any) -> None:
    """
    Refuses to run unless we are authenticating as the default (personal)
    account rather than a service account.

    This project is administered as the project owner (the default account);
    the service account is only for the deployed app. Service-account
    credentials carry a service_account_email; user (default) credentials do
    not.
    """
    sa_email = getattr(credentials, "service_account_email", None)
    if sa_email is not None:
        sys.exit(
            f"Refusing to run as service account '{sa_email}'.\n"
            "This script must run as your default (personal) account.\n"
            "Set gcp_identity=default in .gcp.conf (or unset "
            "GOOGLE_APPLICATION_CREDENTIALS / open a fresh shell), then re-run."
        )


def get_project_number(project_id: str | None, credentials: Any):
    """
    Returns the numeric project number for a project id. The IAP IAM resource
    path is canonically built from the project number.
    """
    crm: typing.Any = discovery.build("cloudresourcemanager", "v1", credentials=credentials)
    project = crm.projects().get(projectId=project_id).execute()
    return project["projectNumber"]


def iap_resource(project_number: str) -> str:
    """
    Returns the IAM resource path of the IAP-protected Cloud Run service.
    """
    return f"projects/{project_number}/iap_web/cloud_run-{REGION}/services/{SERVICE}"


def read_student_emails() -> list[str]:
    """
    Returns the emails from the students file. A clearly invalid email is a
    fatal error (a typo must not end up granted); a student with no email at
    all is reported and skipped, so name-only entries do not block a sync.
    """
    emails = []
    for owner, email in read_students():
        if email is None:
            print(f"No email for '{owner}' in {STUDENTS_FILE}; skipping.")
        elif "@" not in email:
            sys.exit(f"Invalid email '{email}' for '{owner}' in {STUDENTS_FILE}.")
        else:
            emails.append(email)
    return emails


def get_policy(iap: Any, resource: str):
    """
    Returns the current IAM policy of the IAP resource.
    """
    return iap.v1().getIamPolicy(resource=resource, body={}).execute()


def set_policy(iap: Any, resource: str, policy: dict[str, Any]):
    """
    Replaces the IAM policy of the IAP resource. The policy carries the etag
    from get_policy so concurrent modifications fail instead of clobbering.
    """
    return iap.v1().setIamPolicy(resource=resource, body={"policy": policy}).execute()


def get_role_binding(policy: dict[str, Any]):
    """
    Returns the members list of the access-role binding inside a policy,
    creating an empty binding in the policy if there is none.
    """
    for binding in policy.setdefault("bindings", []):
        if binding["role"] == ROLE:
            return binding["members"]
    members: list[str] = []
    binding = {"role": ROLE, "members": members}
    policy["bindings"].append(binding)
    return members


def iap_enabled(project_id: str, credentials: Any) -> bool | None:
    """
    Returns whether IAP is currently enabled on the Cloud Run service, or
    None if that could not be determined.
    """
    try:
        run: typing.Any = discovery.build("run", "v2", credentials=credentials)
        service = (
            run.projects()
            .locations()
            .services()
            .get(name=f"projects/{project_id}/locations/{REGION}/services/{SERVICE}")
            .execute()
        )
        return bool(service.get("iapEnabled", False))
    except HttpError, google.auth.exceptions.GoogleAuthError, OSError:
        return None


def status(project_id: str, iap: Any, resource: str, credentials: Any) -> None:
    """
    Prints whether IAP is enabled and who currently holds web access.
    """
    enabled = iap_enabled(project_id, credentials)
    if enabled is None:
        print("IAP enabled: unknown (could not query the Cloud Run API)")
    else:
        # the service is deployed --no-allow-unauthenticated, so without IAP
        # it is not public - it is unreachable (403) for everyone
        print(f"IAP enabled: {'yes' if enabled else 'NO - nobody can reach the app until IAP is on (see doc/iap.md)'}")
    members = get_role_binding(get_policy(iap, resource))
    if members:
        print(f"Members with {ROLE}:")
        for member in sorted(members):
            print(f"  {member}")
    else:
        print(f"No members hold {ROLE}; nobody can enter the app while IAP is on.")


def grant(iap: Any, resource: str, emails: list[str]) -> None:
    """
    Grants IAP web access to the given emails. Already-granted emails are
    skipped. Prints what happened.
    """
    policy = get_policy(iap, resource)
    members = get_role_binding(policy)
    added = []
    for email in emails:
        member = f"user:{email}"
        if member in members:
            print(f"Already granted: {email}")
        else:
            members.append(member)
            added.append(email)
    if not added:
        print("Nothing to do.")
        return
    set_policy(iap, resource, policy)
    for email in added:
        print(f"Granted: {email}")


def revoke(iap: Any, resource: str, emails: list[str]) -> None:
    """
    Revokes IAP web access from the given emails. Prints what happened.
    """
    policy = get_policy(iap, resource)
    members = get_role_binding(policy)
    removed = []
    for email in emails:
        member = f"user:{email}"
        if member in members:
            members.remove(member)
            removed.append(email)
        else:
            print(f"Was not granted anyway: {email}")
    if not removed:
        print("Nothing to do.")
        return
    set_policy(iap, resource, policy)
    for email in removed:
        print(f"Revoked: {email}")


def push_mapping(project_id: str) -> None:
    """
    Replaces the email -> owner mapping in Datastore (kind "student", key =
    email) with the students file content. The app reads this mapping to
    decide which machines each signed-in student may see; it picks up
    changes within about a minute, no redeploy needed.
    """
    client = datastore.Client(project=project_id)
    wanted = {email.lower(): owner for owner, email in read_students() if email is not None and "@" in email}
    removed = 0
    for entity in client.query(kind="student").fetch():
        if entity.key.name not in wanted:
            client.delete(entity.key)
            removed += 1
    for email, owner in wanted.items():
        entity = datastore.Entity(key=client.key("student", email))
        entity["owner"] = owner
        client.put(entity)
    print(f"Datastore mapping updated: {len(wanted)} students, {removed} stale entries removed.")


def sync(iap: Any, resource: str, project_id: str, *, prune: bool) -> None:
    """
    Grants access to every email in the students file and pushes the
    email -> owner mapping to Datastore for the app. With prune, also
    revokes user: members that are not in the file (other member types, like
    serviceAccount: or domain:, are never touched).
    """
    emails = read_student_emails()
    sync_grants(iap, resource, emails, prune=prune)
    push_mapping(project_id)


def sync_grants(iap: Any, resource: str, emails: list[str], *, prune: bool) -> None:
    """
    Makes the IAP role grants match the given emails; see sync.
    """
    policy = get_policy(iap, resource)
    members = get_role_binding(policy)
    wanted = {f"user:{email}" for email in emails}
    current_users = {member for member in members if member.startswith("user:")}
    to_add = sorted(wanted - current_users)
    to_remove = sorted(current_users - wanted) if prune else []
    if not to_add and not to_remove:
        print(f"Already in sync: {len(wanted)} students have access.")
        return
    for member in to_add:
        members.append(member)
    for member in to_remove:
        members.remove(member)
    set_policy(iap, resource, policy)
    for member in to_add:
        print(f"Granted: {member.removeprefix('user:')}")
    for member in to_remove:
        print(f"Revoked: {member.removeprefix('user:')}")
    extra = sorted(current_users - wanted) if not prune else []
    for member in extra:
        print(f"Not in file (kept, use --prune to revoke): {member.removeprefix('user:')}")


def list_brands(iap: Any, project_number: str):
    """
    Returns the OAuth brands (consent screens) of the project. A project has
    at most one.
    """
    try:
        response = iap.projects().brands().list(parent=f"projects/{project_number}").execute()
    except HttpError as error:
        if "organization" in str(error):
            sys.exit(
                "GCP refuses brand (consent screen) API calls for projects that\n"
                "do not belong to an organization; this project is owned by a\n"
                "personal account. Configure the OAuth consent screen once in\n"
                "the console instead: APIs & Services -> OAuth consent screen\n"
                "(see doc/iap.md)."
            )
        raise
    return response.get("brands", [])


def print_brand(brand: dict[str, Any]) -> None:
    """
    Prints one OAuth brand in a readable form.
    """
    print(f"  name: {brand['name']}")
    print(f"  title: {brand.get('applicationTitle', 'N/A')}")
    print(f"  support email: {brand.get('supportEmail', 'N/A')}")
    internal = brand.get("orgInternalOnly", False)
    print(f"  internal only: {internal}")
    if internal:
        print(
            "  NOTE: internal-only brands reject plain gmail users; make the app\n"
            "  External and publish it in the console OAuth consent screen page."
        )


def consent_status(iap: Any, project_number: str) -> None:
    """
    Prints the OAuth consent screen (brand) of the project, if any.
    """
    brands = list_brands(iap, project_number)
    if not brands:
        print("No OAuth consent screen (brand) configured yet; run consent-create.")
        return
    for brand in brands:
        print("OAuth consent screen:")
        print_brand(brand)


def consent_create(iap: Any, project_number: str, title: str, email: str) -> None:
    """
    Creates the OAuth consent screen (brand) of the project unless one
    already exists. The support email must be owned by the account running
    this script.
    """
    brands = list_brands(iap, project_number)
    if brands:
        print("An OAuth consent screen already exists, not creating another:")
        for brand in brands:
            print_brand(brand)
        return
    brand = (
        iap.projects()
        .brands()
        .create(
            parent=f"projects/{project_number}",
            body={"applicationTitle": title, "supportEmail": email},
        )
        .execute()
    )
    print("Created OAuth consent screen:")
    print_brand(brand)


def show_input_sample() -> None:
    """
    Prints a sample of the input expected in data.gi/students.txt.
    """
    print("# <owner-name> [email]; # starts a comment")
    for name in ("alice", "bob", "carol"):
        print(f"{name} {name}@gmail.com")


Command = Callable[[argparse.Namespace, dict[str, Any]], object]


def command(parser: argparse.ArgumentParser, run: Command) -> None:
    """Sets what a subcommand runs."""
    parser.set_defaults(func=run)


def main() -> None:
    """Main entry point and command-line parser."""
    parser = argparse.ArgumentParser(description="Manage IAP access to the Cloud Run app.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Status command
    status_parser = subparsers.add_parser("status", help="Show whether IAP is on and who has access.")
    command(status_parser, lambda _args, ctx: status(ctx["project_id"], ctx["iap"], ctx["resource"], ctx["credentials"]))

    # Grant command
    grant_parser = subparsers.add_parser("grant", help="Grant IAP access to one or more emails.")
    grant_parser.add_argument("emails", nargs="+", help="Email addresses to grant access to.")
    command(grant_parser, lambda args, ctx: grant(ctx["iap"], ctx["resource"], args.emails))

    # Revoke command
    revoke_parser = subparsers.add_parser("revoke", help="Revoke IAP access from one or more emails.")
    revoke_parser.add_argument("emails", nargs="+", help="Email addresses to revoke access from.")
    command(revoke_parser, lambda args, ctx: revoke(ctx["iap"], ctx["resource"], args.emails))

    # Sync command
    sync_parser = subparsers.add_parser(
        "sync",
        help=f"Grant access to every student email in {STUDENTS_FILE}.",
    )
    sync_parser.add_argument(
        "--prune",
        action="store_true",
        help="Also revoke user grants that are not in the file.",
    )
    command(sync_parser, lambda args, ctx: sync(ctx["iap"], ctx["resource"], ctx["project_id"], prune=args.prune))

    # Push-roster command
    push_parser = subparsers.add_parser(
        "push-roster",
        help=f"Push the email -> owner roster from {STUDENTS_FILE} to Datastore for the app (no IAP grants).",
    )
    command(push_parser, lambda _args, ctx: push_mapping(ctx["project_id"]))

    # Consent-status command
    consent_status_parser = subparsers.add_parser(
        "consent-status",
        help="Show the OAuth consent screen (brand) of the project.",
    )
    command(consent_status_parser, lambda _args, ctx: consent_status(ctx["iap"], ctx["project_number"]))

    # Consent-create command
    consent_create_parser = subparsers.add_parser(
        "consent-create",
        help="Create the OAuth consent screen (brand) needed by IAP.",
    )
    consent_create_parser.add_argument("--title", required=True, help="Application title shown on the login page.")
    consent_create_parser.add_argument("--email", required=True, help="Support email (must be owned by you).")
    command(
        consent_create_parser,
        lambda args, ctx: consent_create(ctx["iap"], ctx["project_number"], args.title, args.email),
    )

    # Show-input-sample command
    sample_parser = subparsers.add_parser(
        "show-input-sample",
        help="Show a sample of the expected student emails file.",
    )
    command(sample_parser, lambda _args, _ctx: show_input_sample())

    args = parser.parse_args()
    credentials, project_id = google.auth.default()
    require_default_account(credentials)
    iap = discovery.build("iap", "v1", credentials=credentials)
    project_number = get_project_number(project_id, credentials)
    context = {
        "credentials": credentials,
        "project_id": project_id,
        "project_number": project_number,
        "iap": iap,
        "resource": iap_resource(project_number),
    }
    args.func(args, context)


if __name__ == "__main__":
    main()
