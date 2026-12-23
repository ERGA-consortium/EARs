"""
EAR bot — automated peer-review coordinator for ERGA Assembly Reports.

Entry point: run as ``python ear_bot_reviewer.py <flag>`` from a GitHub
Actions workflow (see .github/workflows/).  One flag is required:

    --supervisor   Validate a new/updated PR, pre-review the EAR data in the
                   PDF, assign a supervisor and ask a reviewer.
    --comment      React to a new issue comment (Yes / No / add reviewer / CLEAR).
    --search       Scheduled scan: advance timed-out reviewer requests, ping
                   inactive PRs and apply DELAYED/STALLED labels. Posts only
                   in office hours (9:00 to 17:00 Berlin time, working days).
    --manual-review  Adopt a reviewer requested by hand: free the reviewers
                   the bot asked and mark the requested one busy.
    --approve      Thank the reviewer after they submit an approved review.
    --merge        Finalise a merged or closed PR: update CSVs, generate
                   YAML, post to Slack (ERGA-BGE only).

Required environment variables (injected by workflows):
    GITHUB_APP_TOKEN    Short-lived token from actions/create-github-app-token.
    GITHUB_REPOSITORY   Owner/repo string (e.g. "ERGA-consortium/EARs").
    PR_NUMBER           PR number (most flags).
    COMMENT_TEXT        Raw comment body (--comment only).
    COMMENT_AUTHOR      Comment author login (--comment only).
    REVIEWER            Reviewer login (--approve and --manual-review).
    REQUESTER           Login of whoever requested the review (--manual-review only).
    MERGED_STATUS       "true" or "false" (--merge only).
    SLACK_TOKEN         Slack bot token (--merge only, ERGA-BGE PRs).
    SLACK_CHANNEL_ID    Target Slack channel ID (--merge only).

Customisation notes:
  - valid_projects: add or remove project labels in EARBotReviewer.__init__
    and in the label filters of the workflows.
  - Deadline length (3 working days, 100 working hours for old PRs): change
    the hours in _deadline().
  - NEW_SYSTEM_FROM: the release day; older PRs keep the old system.
  - Inactivity ping after 7 working days: PING_AFTER_HOURS. DELAYED/STALLED
    after 4 calendar weeks: _check_pr_activity().
  - Office hours and holidays (24 December to 1 January): in_office_hours()
    and is_working_day(). They also apply to the reviewer deadlines.
  - Slack posting is skipped for non-BGE projects; adjust the condition in
    closed_pr() to enable it for other project types.
"""
import base64
import os
import re
import subprocess
import sys
import tempfile
import time
from argparse import ArgumentParser
from datetime import datetime, timedelta

import pytz
import yaml
from github import Auth, Github, GithubException, UnknownObjectException

root_folder = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.append(os.path.join(root_folder, "scripts"))
import pre_review  # noqa: E402
import get_EAR_reviewer  # noqa: E402

cet = pytz.timezone("Europe/Berlin")  # Berlin time for everyone, summer time included

# Inactivity ping: after 7 working days without activity, and again 7 working
# days after the last ping. PING_TEXT is how the bot finds its last ping.
PING_AFTER_HOURS = 7 * 24
PING_TEXT = "without any movements on this PR!"

# PRs opened on or after this day use the new system: pre-review of the EAR data
# in the PDF and 3 working days to reply. Older PRs keep the old system (no
# pre-review, 100 working hours). Set it on the release day, e.g.
# datetime(2026, 12, 1, tzinfo=pytz.utc); while it is None every PR is old.
NEW_SYSTEM_FROM = datetime(2026, 11, 17, tzinfo=pytz.utc)


def is_new_system(pr):
    return NEW_SYSTEM_FROM is not None and pr.created_at >= NEW_SYSTEM_FROM


def is_working_day(moment):
    """Monday to Friday, except 24 December to 1 January."""
    holiday = (moment.month == 12 and moment.day >= 24) or (
        moment.month == 1 and moment.day == 1
    )
    return moment.weekday() < 5 and not holiday


def in_office_hours(moment):
    """When the bot may post on its own schedule: 9:00 to 17:00 Berlin time on working days."""
    moment = moment.astimezone(cet)
    return is_working_day(moment) and 9 <= moment.hour < 17


def add_working_hours(start, hours):
    """start plus hours, counting only working days (weekends and holidays are skipped)."""
    current_date = start.astimezone(cet)
    added_hours = timedelta(hours=0)
    total_hours = timedelta(hours=hours)
    while added_hours != total_hours:
        remaining_hours = total_hours - added_hours
        time_to_add = min(remaining_hours, timedelta(days=1))
        if is_working_day(current_date + time_to_add):
            added_hours += time_to_add
        else:
            time_to_add = timedelta(days=1)
        current_date += time_to_add
    return current_date.astimezone(cet)


def _get_local_path(filename):
    return os.path.join(root_folder, filename)


def commit(repo, path, message, content):
    try:
        contents = repo.get_contents(path)
        if not isinstance(contents, list):
            repo.update_file(contents.path, message, content, contents.sha)
            print(f"Updated {path} file.")
        else:
            print(f"{path} file could not be updated.")
    except UnknownObjectException:
        try:
            repo.create_file(path, message, content)
            print(f"Created {path} file.")
        except Exception as e:
            print(f"Error creating {path} file.\n\n{content}\n\n\n{e}")
    except Exception as e:
        print(f"Error updating {path} file.\n{e}")


class EAR_get_reviewer:
    """Thin wrapper around the CSV data files and get_EAR_reviewer helpers.

    Fetches ``rev/reviewers_list.csv`` from the GitHub repo on construction
    and exposes methods to select supervisors/reviewers and to commit updates
    back to the repo.

    To point the bot at different CSV paths, change the class-level constants
    REVIEWERS_CSV and EAR_REVIEWS_CSV.
    """

    REVIEWERS_CSV = "rev/reviewers_list.csv"
    EAR_REVIEWS_CSV = "rev/EAR_reviews.csv"

    def __init__(self, repo) -> None:
        self.repo = repo
        csv_data = self._fetch_csv_from_repo(self.REVIEWERS_CSV)
        self.data = get_EAR_reviewer.parse_csv(csv_data)

    def _fetch_csv_from_repo(self, csv_path):
        contents = self.repo.get_contents(csv_path)
        if isinstance(contents, list):
            raise Exception(f"Expected a file, got a directory: {csv_path}")
        csv_data = contents.decoded_content.decode("utf-8")
        if not csv_data:
            raise Exception(f"The CSV file is empty: {csv_path}")
        return csv_data

    def get_supervisor(self, user, calling_institution):
        try:
            selected_supervisor = get_EAR_reviewer.select_random_supervisor(
                self.data, user, calling_institution
            )
            if selected_supervisor is None:
                raise Exception("No supervisor selected")
            return selected_supervisor.get("Github ID")
        except Exception as e:
            raise Exception(f"No eligible supervisors found.\n{e}")

    def get_reviewer(self, institution, project, exclude_ids=()):
        """The best reviewer and the selection report, from one selection run."""
        candidates, top, reason = get_EAR_reviewer.select_best_reviewer(
            self.data, institution, project, exclude_ids=exclude_ids
        )
        if not top:
            raise Exception("No eligible candidates found.")
        report = get_EAR_reviewer.format_report(
            candidates, top, reason, now=datetime.now(tz=cet)
        )
        return top[0]["Github ID"], report

    def add_pr(
        self,
        pr_url,
        species,
        tag,
        requester_name,
        requester_affiliation,
        reviewer_name,
        reviewer_affiliation,
        supervisor_name,
        supervisor_affiliation,
        interaction_count,
        open_date,
        approval_date,
        other_participants,
        notes,
    ):
        values = [
            pr_url, species, tag, requester_name, requester_affiliation,
            reviewer_name, reviewer_affiliation, supervisor_name,
            supervisor_affiliation, str(interaction_count), open_date,
            approval_date, other_participants, notes,
        ]

        def append_row(text):
            headers = text.splitlines()[0].split(",")
            if not text.endswith("\n"):
                text += "\n"
            return text + get_EAR_reviewer.to_csv(
                [dict(zip(headers, values))], headers, include_header=False
            )

        self._update_file(self.EAR_REVIEWS_CSV, "Add new EAR review", append_row)
        print(f"Added {reviewer_name} to the EAR reviews CSV file.")

    def update_roster(self, change):
        """Apply change(data) to the current reviewers list and commit it.

        The file is read again right before writing and committed against that
        read, so a run that started earlier cannot overwrite newer updates.
        change() is one of the get_EAR_reviewer record_* functions.
        """

        def apply(text):
            self.data = get_EAR_reviewer.parse_csv(text)
            change(self.data)
            return get_EAR_reviewer.to_csv(self.data)

        self._update_file(self.REVIEWERS_CSV, "Update reviewers list", apply)

    def _update_file(self, path, message, edit, attempts=3):
        """Commit edit(current text) to path; on a conflict, read it again and retry."""
        new_text = None
        for attempt in range(attempts):
            contents = self.repo.get_contents(path)
            if isinstance(contents, list):
                raise Exception(f"Expected a file, got a directory: {path}")
            old_text = contents.decoded_content.decode("utf-8")
            if old_text == new_text:
                # Our write landed although the call failed (e.g. a retried 5xx): don't apply it twice.
                print(f"Updated {path}.")
                return
            new_text = edit(old_text)
            if new_text == old_text:
                print(f"{path}: nothing to update.")
                return
            try:
                self.repo.update_file(path, message, new_text, contents.sha)
                print(f"Updated {path}.")
                return
            except GithubException as e:
                # 409: someone else committed since our read.
                if e.status != 409 or attempt == attempts - 1:
                    raise
                print(f"{path} changed while updating it, trying again.")
                time.sleep(2)  # let the newer commit show up in the next read


class EARBotReviewer:
    """Main bot class — one instance per workflow run.

    Reads all required state from environment variables (set by the calling
    workflow) and from the GitHub API via PyGithub.  Each public method
    corresponds to one CLI flag and one workflow stage.
    """

    # New PDFs carry their data as JSON; older ones only work with the old text scraper.
    EARPDF_TO_YAML_SCRIPTS = ("scripts/EARpdf_to_yaml.py", "scripts/legacy/EARpdf_to_yaml.py")

    def __init__(self) -> None:
        token = os.getenv("GITHUB_APP_TOKEN")
        if not token:
            raise Exception("GITHUB_APP_TOKEN environment variable is not set")
        g = Github(auth=Auth.Token(token))
        self.repo = g.get_repo(str(os.getenv("GITHUB_REPOSITORY")))
        self.EAR_reviewer = EAR_get_reviewer(self.repo)
        self.pr_number = os.getenv("PR_NUMBER")
        self.comment_text = os.getenv("COMMENT_TEXT")
        self.comment_author = os.getenv("COMMENT_AUTHOR")
        self.reviewer = os.getenv("REVIEWER")
        self.requester = os.getenv("REQUESTER")
        self.valid_projects = ["ERGA-BGE", "ERGA-Pilot", "ERGA-Community", "ERGA-CBP", "ERGA-ATLASea"]

    def find_supervisor(self):
        """Validate the PR and request supervisor confirmation (--supervisor flag).

        Triggered by WF1 on PR open, reopen, synchronise, or body edit.
        Checks that exactly one PDF was added (not modified), that the PR body
        contains valid Project/Species/Affiliation fields, and that the project
        label is one of valid_projects, then pre-reviews the EAR data stored in
        the PDF (see pre_review.py).  Applies ERROR! on any failure.
        On success, applies the project label, assigns a random active
        supervisor from a different institution (no OK needed) and asks the
        first reviewer.

        Customisation: to change what the bot checks in the PR body, modify
        _search_in_body() calls below; to change the welcome message or
        supervisor ping wording, edit the create_issue_comment() calls.
        """
        # Will run when a new PR is opened
        if not self.pr_number:
            raise Exception("PR_NUMBER environment variable is not set")
        pr = self.repo.get_pull(int(self.pr_number))

        action_type = os.getenv("ACTION_TYPE")
        error_label_existed = "ERROR!" in (label.name for label in pr.get_labels())
        if action_type == "edited" and not error_label_existed:
            return

        researcher = pr.user.login
        files_changed = pr.get_files()

        if files_changed.totalCount != 1:
            pr.create_issue_comment(
                f"Attention @{researcher}, you have changed more than one file!\n"
                "Please make sure to update only the EAR PDF file."
            )
            pr.add_to_labels("ERROR!")
            raise Exception("More than one file changed.")
        elif files_changed[0].status == "modified":
            pr.create_issue_comment(
                f"Hi @{researcher} this looks like an update of an approved EAR. I will flag the PR to call the attention of a supervisor to handle this :)"
            )
            pr.add_to_labels("EAR-UPDATE")
            print("EAR PDF file was modified.")
            sys.exit(0)

        if not pr.body:
            pr.create_issue_comment(
                f"Attention @{researcher}, it seems you want to start the reviewing process of an EAR, but the PR has an empty body.\n"
                "Please check the [Wiki](https://github.com/ERGA-consortium/EARs/wiki/Reviewers-section) if you need to refresh something."
            )
            pr.add_to_labels("ERROR!")
            raise Exception("Empty PR description.")

        project = self._search_in_body(pr, "Project")
        species = self._search_in_body(pr, "Species").strip("_* ")  # written in italics sometimes
        calling_institution = self._search_for_institution(pr)

        if project not in self.valid_projects:
            pr.create_issue_comment(
                f"Attention @{researcher}, you have entered an invalid `Project:` field!\n"
                f"Please use one of the following project names: {', '.join(self.valid_projects)}"
            )
            pr.add_to_labels("ERROR!")
            raise Exception(f"Invalid project name: {project}")

        if not any(
            "I added the corresponding tag" in comment.body
            for comment in pr.get_issue_comments().reversed
        ):
            pr.create_issue_comment(
                f"Hi @{researcher}, thanks for sending the EAR of _{species}_.\n"
                + (
                    # The pre-review comes next and can still stop the PR, so promise nothing yet.
                    "I added the corresponding tag to the PR. I will check the EAR first,"
                    " and once it passes I will contact a supervisor and a reviewer."
                    if is_new_system(pr)
                    else "I added the corresponding tag to the PR and will contact a supervisor and a reviewer ASAP."
                )
            )

        if not any(label.name in self.valid_projects for label in pr.get_labels()):
            pr.add_to_labels(project)

        if not self._pre_review(pr, files_changed[0], project, species):
            pr.add_to_labels("ERROR!")
            raise Exception("The pre-review failed.")

        if error_label_existed and action_type != "reopened":
            pr.remove_from_labels("ERROR!")

        if not pr.assignees:
            # No OK needed: another supervisor takes over by changing the assignee.
            supervisor = self.EAR_reviewer.get_supervisor(
                researcher, calling_institution
            )
            pr.add_to_assignees(supervisor)
            pr.create_issue_comment(
                f"Hi @{supervisor}, you are the [supervisor](https://github.com/ERGA-consortium/EARs/wiki/Supervisors-(assignee)-section) of this assembly.\n"
                "I will look for a reviewer now. If another supervisor takes over, just change the assignee."
            )
            self.find_reviewer([self.repo.get_pull(pr.number)])
            return  # just assigned: nobody to tell about an updated PDF yet

        if action_type == "synchronize" and pr.assignees:
            # GitHub drops a reviewer from requested_reviewers once they submit a
            # review, so also look at who reviewed (oldest first: the appointed one).
            supervisor = pr.assignee.login.lower()
            not_them = {supervisor, pr.user.login.lower()}
            pending = [user.login.lower() for user in pr.requested_reviewers]
            reviewed = [
                review.user.login.lower()
                for review in pr.get_reviews()
                if review.user and str(review.user.type).lower() != "bot"
            ]
            reviewer = next(
                (who for who in pending + reviewed if who not in not_them),
                supervisor,
            )
            pr.create_issue_comment(f"Attention @{reviewer}, the EAR PDF was updated.")

        if action_type == "reopened" and pr.assignees:
            supervisor = pr.assignee.login
            pr.create_issue_comment(
                f"Attention @{supervisor}!\n"
                "The PR has been re-opened. Please check that everything looks OK."
            )

    def find_reviewer(self, prs=[], reject=False, scheduled=False):
        """Find and ask the next eligible reviewer for each open PR (--search flag).

        Called directly after the supervisor is assigned (via find_supervisor()),
        and also by WF3 on schedule to advance timed-out requests.

        Args:
            prs:    List of PR objects to process.  Defaults to all open PRs.
            scheduled: True for the WF3 run. Then the bot only posts (timeouts,
                    new asks, inactivity pings) in office hours, 9:00 to 17:00
                    Berlin time on working days; labels are still updated.
            reject: If True, treats the current reviewer as having declined
                    (used when comment() receives a "No" reply).

        Skips PRs without a project label entirely.  For the remaining EAR
        PRs, calls _check_pr_activity() regardless of the other skip
        conditions to keep DELAYED/STALLED labels up to date, then skips
        those with a pending review request, an accepted review, or no
        assigned supervisor.

        Customisation: the timeout window (3 working days, 100 working hours
        for old PRs) comes from _deadline().
        """
        # Will run when supervisor approves to be a assignee, or when there is a rejection or a deadline passed for a reviewer
        if not prs:
            prs = list(self.repo.get_pulls(state="open"))

        current_date = datetime.now(tz=cet)
        # Replies to something a person just did stay immediate.
        can_post = not scheduled or in_office_hours(current_date)
        if not can_post:
            print("Outside office hours: only updating labels, not posting.")

        for pr in prs:
            labels = {label.name for label in pr.get_labels()}
            if not labels & set(self.valid_projects):
                continue
            # The inactivity ping is a scheduled message, never a reply.
            self._check_pr_activity(pr, current_date, can_post and scheduled)
            if not can_post:
                continue
            if (
                pr.get_review_requests()[0].totalCount > 0
                or pr.get_reviews().totalCount > 0
                or not pr.assignees
            ):
                continue
            old_reviewers_list = self._search_comment_user(pr, "do you agree to review")
            last_comment_date = self._search_last_comment_time(
                pr, text="do you agree to review"
            )
            # After a No or a timeout with nobody left to ask, the last ask is answered
            # already: don't time it out again (and ping the supervisor) on every run.
            moved_on = self._search_last_comment_time(
                pr, text="I will look for the next reviewer"
            )
            # A No is a No, even after the deadline (WF3 may not have run yet).
            deadline_passed = not reject and bool(
                last_comment_date
                and self._deadline(last_comment_date, pr) < current_date
                and not (moved_on and moved_on > last_comment_date)
            )
            try:
                institution = self._search_for_institution(pr)
                project = self._search_in_body(pr, "Project")
                if project not in self.valid_projects:
                    raise Exception(
                        f"Invalid project name in the PR body: {project!r}. "
                        f"Please use one of the following project names: {', '.join(self.valid_projects)}"
                    )
                if deadline_passed or reject:
                    message = (
                        f"@{old_reviewers_list[0]} Time is out! I will look for the next reviewer on the list :)"
                        if deadline_passed
                        else f"@{old_reviewers_list[0]} Ok thank you, I will look for the next reviewer on the list :)"
                    )
                    pr.create_issue_comment(message)

                if deadline_passed or reject or not old_reviewers_list:
                    # Never the submitter, the supervisor, or anyone already asked on this PR.
                    exclude = (
                        old_reviewers_list
                        + [pr.user.login]
                        + [assignee.login for assignee in pr.assignees]
                    )
                    new_reviewer, get_EAR_reviewer_print = (
                        self.EAR_reviewer.get_reviewer(institution, project, exclude)
                    )
                    pr.create_issue_comment(f"```\n{get_EAR_reviewer_print}```")
                    pr.create_issue_comment(
                        f"Hi @{new_reviewer}, do you agree to review this assembly?\n"
                        "Please reply to this message only with **Yes** or **No** by"
                        f" {self._deadline(current_date, pr).strftime('%d-%b-%Y at %H:%M CET')}"
                    )
                    self.EAR_reviewer.update_roster(
                        lambda data: get_EAR_reviewer.record_assignment(
                            data, [new_reviewer], busy=True
                        )
                    )
            except Exception as e:
                supervisor = pr.assignee.login
                problem = "requires your involvement to sort it out."
                # Retried on every run: say it once until something else happens.
                last_bot = next(
                    (c for c in pr.get_issue_comments().reversed if self._is_bot_user(c)), None
                )
                if not (last_bot and problem in last_bot.body):
                    pr.create_issue_comment(
                        f"Hi @{supervisor}, it looks like there is a problem with this PR that {problem}"
                    )
                pr.add_to_labels("ERROR!")
                print(f"Error while finding reviewer for PR #{pr.number}:\n{e}")

    def comment(self):
        """Route a new PR comment to the appropriate action (--comment flag).

        Triggered by WF2+4 on every issue_comment event for PRs that carry a
        project label.  Handles four cases:

        1. Any supervisor writes "@erga-ear-bot add reviewer @user" on an open
           PR → requests the review and adopts @user like the Reviewers button.
        2. Supervisor has been assigned but no reviewer yet — author is the
           most-recently-asked reviewer:
           "yes" → formally requests the review and marks others as not busy.
           "no"  → calls find_reviewer(reject=True) to move to the next one.
        3. Any supervisor on a *closed* PR comments "@erga-ear-bot CLEAR" →
           removes all labels and resets reviewer busy status.
        4. Anything else → exits silently.

        Customisation: the CLEAR command string is checked case-insensitively
        in comment_text; change "@erga-ear-bot clear" here and in the README
        if you rename the bot account.
        """
        # Will run when there is a new comment
        try:
            if not self.comment_text or not self.comment_author or not self.pr_number:
                raise Exception("Missing required environment variables")
            comment_text = self.comment_text.lower()
            comment_author = self.comment_author.lower()
            pr = self.repo.get_pull(int(self.pr_number))
        except Exception as e:
            print(f"Missing required environment variables.\n{e}")
            sys.exit(1)

        supervisors = [
            reviewer["Github ID"].lower()
            for reviewer in self.EAR_reviewer.data
            if reviewer["Supervisor"] == "Y"
            and reviewer["Github ID"].lower() != pr.user.login.lower()
        ]

        add_reviewer = re.search(
            r"@erga-ear-bot\s+add\s+reviewer\s+@([a-z0-9-]+)", comment_text
        )
        if add_reviewer and comment_author in supervisors and pr.state == "open":
            self._add_reviewer(pr, add_reviewer[1], comment_author)
            return

        if (
            comment_author in supervisors
            and "@erga-ear-bot clear" in comment_text
            and pr.state == "closed"
        ):
            comment_reviewer = self._search_comment_user(pr, "do you agree to review")
            self.EAR_reviewer.update_roster(
                lambda data: get_EAR_reviewer.record_assignment(
                    data, set(comment_reviewer), busy=False
                )
            )
            for label in pr.get_labels():
                pr.remove_from_labels(label)

        if not pr.assignees:
            # The bot assigns the supervisor itself once the PR passes its checks.
            print("No supervisor is assigned yet.")
            sys.exit()
        else:
            print(
                "The PR has already been assigned to a supervisor.\nChecking for the reviewer..."
            )
            if pr.get_review_requests()[0].totalCount > 0:
                print("The PR is already assigned to a reviewer.")
                sys.exit()
            if pr.get_reviews().totalCount > 0:
                print("The PR already has a review.")
                sys.exit()
            if comment_author in map(
                str.lower, [rr.login for rr in pr.requested_reviewers]
            ):
                print("The reviewer has already been assigned.")
                sys.exit()

            comment_reviewer = self._search_comment_user(pr, "do you agree to review")
            if not comment_reviewer or (
                comment_reviewer and comment_author != comment_reviewer[0]
            ):
                print("The reviewer is not the one who was asked to review the PR.")
                sys.exit()

            first_line = ""
            for line in comment_text.split("\n"):
                stripped = line.strip()
                if stripped and not stripped.startswith(">"):
                    first_line = stripped
                    break

            if bool(re.search(r"\byes\b", first_line)):
                self._release_asked(pr, keep=comment_author)
                pr.create_review_request([comment_author])
                pr.create_issue_comment(
                    "Thanks for agreeing!\n"
                    "I appointed you as the EAR reviewer.\n"
                    "I will track this as one of your _Working PRs_ until you finish this review.\n"
                    "Please check the [Wiki](https://github.com/ERGA-consortium/EARs/wiki/Reviewers-section)"
                    " if you need to refresh something. (and remember that you must download the EAR PDF to"
                    " be able to click on the link to the contact map file!)\n"
                    "Contact the PR assignee for any issues."
                )
            elif bool(re.search(r"\bno\b", first_line)):
                self.find_reviewer([pr], reject=True)
            else:
                current_date = datetime.now(tz=cet)
                pr.create_issue_comment(
                    f"Invalid confirmation!\nHi @{comment_author}, do you agree to review this assembly?\n"
                    "Please reply to this message only with **Yes** or **No** by"
                    f" {self._deadline(current_date, pr).strftime('%d-%b-%Y at %H:%M CET')}"
                )
                print("Invalid comment text.")
                sys.exit()

    def manual_reviewer(self):
        """Adopt a reviewer requested by hand instead of via Yes (--manual-review flag).

        Triggered by WF3b when a person (not the bot) requests a review.
        Marks everyone the bot asked as not busy, marks the requested reviewer
        busy, and tells the reviewer still being asked that no reply is needed.
        Does nothing if a reviewer was already appointed, so the counts are
        adjusted only once per PR.
        """
        if not self.pr_number or not self.reviewer or not self.requester:
            print("Missing required environment variables.")
            sys.exit(1)
        pr = self.repo.get_pull(int(self.pr_number))
        if self._reviewer_appointed(pr):
            print("A reviewer was already appointed for this PR.")
            sys.exit()
        self._adopt_reviewer(pr, self.reviewer.lower(), self.requester)

    def _add_reviewer(self, pr, reviewer, requester):
        """'@erga-ear-bot add reviewer @user' from a supervisor: request and adopt."""
        if self._reviewer_appointed(pr):
            pr.create_issue_comment(
                f"@{requester} a reviewer is already appointed on this PR, so I changed nothing."
            )
            return
        try:
            pr.create_review_request([reviewer])
        except GithubException as e:
            message = e.data.get("message", e) if isinstance(e.data, dict) else e
            pr.create_issue_comment(
                f"@{requester} I could not request a review from @{reviewer}: {message}"
            )
            return
        self._adopt_reviewer(pr, reviewer, requester)

    def _release_asked(self, pr, keep):
        """The reviewer `keep` takes the PR: update the reviewers list once.

        Everyone else the bot asked is freed (they stay busy until now), each
        request that timed out costs +1 Calling Score, and `keep` becomes busy
        if the bot never asked them. Returns the asked reviewers, newest first.
        """
        asked = self._search_comment_user(pr, "do you agree to review")
        timed_out = self._search_comment_user(pr, "Time is out!")

        def change(data):
            get_EAR_reviewer.record_assignment(data, set(asked) - {keep}, busy=False)
            get_EAR_reviewer.record_timeouts(data, set(timed_out) - {keep})
            if keep not in asked:
                get_EAR_reviewer.record_assignment(data, [keep], busy=True)

        self.EAR_reviewer.update_roster(change)
        return asked

    def _reviewer_appointed(self, pr):
        return any(
            self._is_bot_state(comment)
            and (
                "I appointed you as the EAR reviewer" in comment.body
                or "was assigned manually" in comment.body
            )
            for comment in pr.get_issue_comments()
        )

    def _adopt_reviewer(self, pr, reviewer, requester):
        """Free everyone the bot asked, mark the chosen reviewer busy and say so.

        Shared by the GitHub Reviewers button (--manual-review) and the
        'add reviewer' command, so the two always behave the same.
        """
        if not pr.assignees:
            # Whoever picked the reviewer supervises; merge and approval need an assignee.
            pr.add_to_assignees(requester)
        asked = self._release_asked(pr, keep=reviewer)

        message = (
            f"@{reviewer} was assigned manually as the EAR reviewer by @{requester}.\n"
            "I will track this as one of your _Working PRs_ until you finish this review."
        )
        if asked and asked[0] != reviewer:
            message += f"\n\n@{asked[0]} no need to reply anymore, thanks!"
        pr.create_issue_comment(message)

    def approve_reviewer(self):
        """Post a thank-you comment after the reviewer submits an approval (--approve flag).

        Triggered by WF5 (two-step artifact pattern) when a pull_request_review
        event fires with state == 'approved'.  Verifies that the reviewer who
        submitted the review matches the one who accepted the request, then
        posts a congratulations comment to the researcher and notifies the
        supervisor to merge.

        Customisation: edit the create_issue_comment() call to change the
        approval message wording.
        """
        # Will run when there is a new review
        try:
            if not self.pr_number or not self.reviewer:
                raise Exception("Missing required environment variables")
            pr = self.repo.get_pull(int(self.pr_number))
            reviewer = self.reviewer.lower()
        except Exception as e:
            print(f"Missing required environment variables.\n{e}")
            sys.exit(1)
        supervisor = pr.assignee.login
        researcher = pr.user.login
        comment_reviewer = pr.get_reviews()
        if comment_reviewer.totalCount == 0 or (
            comment_reviewer.totalCount > 0
            and comment_reviewer[0].user.login.lower() != reviewer
        ):
            print("The reviewer is not the one who agreed to review the PR.")
            sys.exit()
        pr.create_issue_comment(
            f"Thanks @{reviewer} for the review.\n"
            f"I will add a new reviewed species for you to the table when @{supervisor} merges the PR ;)\n\n"
            f"Congrats on the assembly @{researcher}!\n"
            "Please make sure that the fasta file to [upload to ENA](https://github.com/ERGA-consortium/ERGA-submission) is generated based on the final reviewed version of the assembly.\n\n"
            f"After @{supervisor} confirmation, you can start with the assembly submission to save time.\n"
            "The PR will be merged only when the final version of the EAR pdf is available."
        )

    def get_user_info(self, user):
        user_id = user.login
        user_name = user.name or user_id
        return user_id.lower(), user_name

    def closed_pr(self):
        """Finalise a merged or closed PR (--merge flag).

        Triggered by WF6 on pull_request_target [closed].

        Merged with a review:
          - Appends a row to EAR_reviews.csv (via EAR_get_reviewer.add_pr).
          - Updates reviewers_list.csv: reviewer score -1, total +1, last
            review date set, working PRs -1; same-institution reviewers +1.
          - Generates a YAML file next to the PDF (scripts/EARpdf_to_yaml.py,
            or scripts/legacy/EARpdf_to_yaml.py for PDFs without EAR data) and adds
            the submitter, reviewer, supervisor and dates at the end.
          - Posts a Slack announcement (ERGA-BGE projects only).

        Merged without a review (EAR-UPDATE):
          - Only generates the YAML file.

        Closed without merging:
          - Warns the supervisor and adds ERROR! label.

        Customisation:
          - To enable Slack posts for other project types, change the
            ``if self._search_in_body(pr, "Project") == "ERGA-BGE"`` condition.
          - To change the Slack message format, edit the ``slack_post`` string.
          - To skip YAML generation, remove the _add_yaml_file() calls.
        """
        # Will run when the PR is closed
        if not self.pr_number:
            raise Exception("PR_NUMBER environment variable is not set")
        pr = self.repo.get_pull(int(self.pr_number))
        reviews = pr.get_reviews().reversed
        merged = os.getenv("MERGED_STATUS") == "true"
        if merged and reviews.totalCount > 0:
            comment_reviewers = self._search_comment_user(pr, "for the review")
            the_review = next(
                (
                    review
                    for review in reviews
                    if comment_reviewers
                    and review.user.login.lower() == comment_reviewers[0]
                ),
                reviews[0],
            )
            open_date = pr.created_at.strftime("%Y-%m-%d")
            submitted_at = datetime.now(tz=cet).strftime("%Y-%m-%d")

            researcher_id, researcher_name = self.get_user_info(pr.user)
            supervisor_id, supervisor_name = self.get_user_info(pr.assignee)
            reviewer_id, reviewer_name = self.get_user_info(the_review.user)

            interaction_count = 0
            other_participants = set()
            for comment in list(pr.get_issue_comments()) + list(reviews):
                body = comment.body.strip()
                if not body:
                    continue
                if self._is_bot_user(comment):
                    if "do you agree to" in body:
                        interaction_count -= 1
                else:
                    interaction_count += 1
                    comment_user_id, comment_user_name = self.get_user_info(
                        comment.user
                    )
                    if comment_user_id not in {
                        researcher_id,
                        supervisor_id,
                        reviewer_id,
                    }:
                        other_participants.add(comment_user_name)

            supervisor_institution = ""
            reviewer_institution = ""
            for entry in self.EAR_reviewer.data:
                github_id = entry.get("Github ID", "").lower()
                full_name = entry.get("Full Name")
                if full_name:
                    if github_id == researcher_id:
                        researcher_name = full_name
                    if github_id == supervisor_id:
                        supervisor_name = full_name
                    if github_id == reviewer_id:
                        reviewer_name = full_name
                    if github_id in other_participants:
                        other_participants.remove(github_id)
                        other_participants.add(full_name)
                if github_id == supervisor_id:
                    supervisor_institution = entry.get("Institution", "")
                if github_id == reviewer_id:
                    reviewer_institution = entry.get("Institution", "")

            species = self._search_in_body(pr, "Species").strip("_* ")
            tag = self._search_in_body(pr, "Project")
            researcher_institution = self._search_for_institution(pr)
            other_participants_str = ", ".join(sorted(other_participants))

            self.EAR_reviewer.add_pr(
                pr_url=pr.html_url,
                species=species,
                tag=tag,
                requester_name=researcher_name,
                requester_affiliation=researcher_institution,
                reviewer_name=reviewer_name,
                reviewer_affiliation=reviewer_institution,
                supervisor_name=supervisor_name,
                supervisor_affiliation=supervisor_institution,
                interaction_count=interaction_count,
                open_date=open_date,
                approval_date=submitted_at,
                other_participants=other_participants_str,
                notes="N/A",
            )

            institution = self._search_for_institution(pr)
            self.EAR_reviewer.update_roster(
                lambda data: get_EAR_reviewer.record_review(
                    data, reviewer_id, submitted_at, institution
                )
            )
            EAR_pdf = next(
                file
                for file in pr.get_files()
                if file.filename.lower().endswith(".pdf")
            )
            self._add_yaml_file(
                EAR_pdf.filename,
                review_info={
                    "PR": pr.html_url,
                    "Submitter": researcher_name,
                    "Submitter affiliation": researcher_institution,
                    "Reviewer": reviewer_name,
                    "Reviewer affiliation": reviewer_institution,
                    "Supervisor": supervisor_name,
                    "Supervisor affiliation": supervisor_institution,
                    "Opened": open_date,
                    "Merged": submitted_at,
                },
            )

            if self._search_in_body(pr, "Project") == "ERGA-BGE":
                EAR_pdf_url = re.sub(r"/blob/[\w\d]+/", "/blob/main/", EAR_pdf.blob_url)
                slack_post = (
                    f":tada: *New Assembly Finished!* :tada:\n\n"
                    f"Congratulations to {researcher_name} and the {institution} team for the high-quality assembly of _{species}_\n\n"
                    f"The assembly was reviewed by {reviewer_name}, and the process supervised by {supervisor_name}. The EAR can be found in the following link:\n"
                    f"{EAR_pdf_url}"
                )
                self._create_slack_post(slack_post)
        elif not merged and not pr.assignee:
            # Closed before passing the checks: no supervisor, no reviewer asked, nothing to clear.
            print("Closed before a supervisor was assigned: nothing to clear.")
        elif not merged:
            supervisor = pr.assignee.login
            pr.create_issue_comment(
                f"Attention @{supervisor}!\n"
                "The PR has been closed, but the reviewers will retain their working PR count in case it is re-opened.\n"
                "If the PR is going to remain closed, please instruct me to clear the active tasks."
            )
            pr.add_to_labels("ERROR!")
        else:
            EAR_pdf_filename = next(
                file.filename
                for file in pr.get_files()
                if file.filename.lower().endswith(".pdf")
            )
            self._add_yaml_file(EAR_pdf_filename)
            print("No review has been found for this merged PR.")
            pr.create_issue_comment(
                "The YAML file has been updated based on the new EAR.pdf"
            )

    def _is_bot_user(self, comment):
        user_type = comment.raw_data.get("user", {}).get("type", None)
        return str(user_type).lower() == "bot"

    def _is_bot_state(self, comment):
        """A bot comment the bot may read its own state from (asks, timeouts, appointments).

        The welcome and pre-review comments repeat PR text and PDF data, so a value
        like "@x do you agree to review" there must not look like a request.
        """
        first_line = comment.body.split("\n", 1)[0]
        return self._is_bot_user(comment) and not (
            first_line.startswith("### Automatic pre-review")
            or "thanks for sending the EAR of" in first_line
        )

    def _check_pr_activity(self, pr, current_date, can_post=True):
        """DELAYED/STALLED labels (4 calendar weeks) and the inactivity ping.

        The ping goes to the supervisor after 7 working days without activity,
        and again 7 working days after the last ping, only when can_post (office
        hours on scheduled runs) and while neither label is set.
        """
        four_weeks_ago = current_date - timedelta(weeks=4)
        labels = {label.name for label in pr.get_labels()}

        researcher = pr.user.login.lower()
        activity = self._activity(pr)
        opened = pr.created_at.astimezone(cet)  # also when the author is a bot
        last_activity = max((when for _, when in activity), default=opened)
        last_researcher_activity = max(
            (when for who, when in activity if who in (researcher, "")), default=opened
        )

        # DELAYED: the researcher hasn't commented, reviewed or pushed in 4 weeks
        if last_researcher_activity < four_weeks_ago and "DELAYED" not in labels:
            pr.add_to_labels("DELAYED")
            labels.add("DELAYED")

        # STALLED: nobody has commented, reviewed or pushed in 4 weeks
        if last_activity < four_weeks_ago:
            if "STALLED" not in labels:
                pr.add_to_labels("STALLED")
                labels.add("STALLED")
        elif "STALLED" in labels:
            pr.remove_from_labels("STALLED")
            labels.discard("STALLED")

        if not can_post or labels & {"DELAYED", "STALLED"}:
            return
        if add_working_hours(last_activity, PING_AFTER_HOURS) < current_date:
            supervisor = pr.assignee.login if pr.assignee else pr.user.login
            # Also finds the old "One week without any movements" pings.
            last_ping = self._search_last_comment_time(pr, text=PING_TEXT)
            if not last_ping or (
                add_working_hours(last_ping, PING_AFTER_HOURS) < current_date
            ):
                pr.create_issue_comment(
                    f"Ping @{supervisor},\nSeven working days {PING_TEXT}"
                )

    def _activity(self, pr):
        """(login, time) for everything a person (not the bot) did on the PR.

        Counts comments, reviews, comments on the code and pushes (the date of
        each commit). Opening the PR counts as the author's first activity.
        Login is "" when unknown: a commit whose email isn't linked to a
        GitHub account. Such pushes count for everyone, the author included.
        """
        events = [(pr.user, pr.created_at)]
        for item in list(pr.get_issue_comments()) + list(pr.get_review_comments()):
            events.append((item.user, item.created_at))
        for review in pr.get_reviews():
            if review.submitted_at:
                events.append((review.user, review.submitted_at))
        for commit in pr.get_commits():
            events.append((commit.author, commit.commit.committer.date))
        return [
            (account.login.lower() if account else "", when.astimezone(cet))
            for account, when in events
            if account is None or str(account.type).lower() != "bot"
        ]

    def _search_comment_user(self, pr, text_to_check):
        comment_user = []
        for comment in pr.get_issue_comments().reversed:
            if self._is_bot_state(comment) and text_to_check in comment.body:
                comment_user_re = re.findall(
                    r"\B@([a-z0-9](?:-(?=[a-z0-9])|[a-z0-9]){0,38}(?<=[a-z0-9]))",
                    comment.body,
                    re.IGNORECASE,
                )
                if comment_user_re:
                    comment_user.append(comment_user_re[0].lower())
        return comment_user

    def _search_last_comment_time(self, pr, text=None, from_bot=True, from_user=None):
        for comment in pr.get_issue_comments().reversed:
            is_bot = self._is_bot_user(comment)
            if from_bot != is_bot:
                continue
            if text and (text not in comment.body or (is_bot and not self._is_bot_state(comment))):
                continue
            if from_user and comment.user.login.lower() != from_user.lower():
                continue
            return comment.created_at.astimezone(cet)
        if text:
            return None
        return pr.created_at.astimezone(cet)

    def _search_in_body(self, pr, text_to_check, required=True):
        lines = pr.body.strip().split("\n")
        for line in lines:
            if line.strip().startswith(f"- {text_to_check}:"):
                parts = line.split(":", 1)
                if len(parts) > 1:
                    item_value = parts[1].strip()
                    if item_value:
                        return item_value
        if not required:
            return None
        pr.create_issue_comment(
            f"Attention @{pr.user.login}, the field `{text_to_check}:` is missing or empty!\n"
            f"Please fix the issue by editing your first message (click on the three dots '…' in the top right corner of it)"
        )
        pr.add_to_labels("ERROR!")
        raise Exception(f"Missing {text_to_check} in the PR description.")

    def _search_for_institution(self, pr):
        institution = self._search_in_body(pr, "Affiliation")
        return get_EAR_reviewer.normalize_institution(institution)

    def _pre_review(self, pr, pdf_file, project, species):
        """Post the pre-review of the PR's PDF. False when it has a FAIL."""
        if not is_new_system(pr):
            print("PR opened before the new system: no pre-review.")
            return True
        # The workflow checks out main, so the PR's PDF comes from the API (blobs up to 100 MB).
        blob = self.repo.get_git_blob(pdf_file.sha)
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "EAR.pdf")
            with open(pdf_path, "wb") as fh:
                fh.write(base64.b64decode(blob.content))
            try:
                data = pre_review.ear_data.load(pdf_path)
            except pre_review.ear_data.ConvertError as e:
                pr.create_issue_comment(pre_review.format_comment(error=e))
                return False
        pr_fields = {
            "Species": species,
            "Project": project,
            "ToLID": self._search_in_body(pr, "ToLID", required=False),
        }
        try:
            rows = pre_review.pre_review(data["report"], pr_fields)
        except (AttributeError, TypeError, ValueError) as e:
            # load() checks the format and the Report ID, not the shape of each value.
            pr.create_issue_comment(
                pre_review.format_comment(error=f"the stored data has an unexpected shape ({e})")
            )
            return False
        pr.create_issue_comment(
            pre_review.format_comment(rows, version=data["report"].get("version"))
        )
        return all(level != pre_review.FAIL for level, _, _ in rows)

    def _deadline(self, start_date, pr):
        return add_working_hours(start_date, 72 if is_new_system(pr) else 100)

    def _create_slack_post(self, content):
        from slack_sdk import WebClient

        slack_token = os.getenv("SLACK_TOKEN")
        channel_id = os.getenv("SLACK_CHANNEL_ID")
        if not slack_token or not channel_id:
            print("Error: SLACK_TOKEN or SLACK_CHANNEL_ID not set")
            return False
        client = WebClient(token=slack_token)
        response = client.chat_postMessage(channel=channel_id, text=content)
        if not response["ok"]:
            print("Error creating post in Slack")
            return False
        message_ts = response.get("ts")
        if not message_ts:
            print("Error: No timestamp in Slack response")
            return False
        link = client.chat_getPermalink(channel=channel_id, message_ts=message_ts)[
            "permalink"
        ]
        print(f"Slack post created: {link}")
        return True

    def _add_yaml_file(self, EAR_pdf_filename, review_info=None):
        """Make the YAML with the new script, or the old one for PDFs without EAR data,
        add the review details at the end and commit it next to the PDF.

        Without review_info (an EAR-UPDATE), the review details of the YAML being
        replaced are kept.
        """
        pdf_path = _get_local_path(EAR_pdf_filename)
        yaml_filename = EAR_pdf_filename.replace(".pdf", ".yaml")
        kept_review = ""
        if review_info is None and os.path.exists(_get_local_path(yaml_filename)):
            with open(_get_local_path(yaml_filename)) as file:
                old_yaml = file.read()
            kept_review = old_yaml[old_yaml.find("\nEAR review:"):] if "\nEAR review:" in old_yaml else ""
        for script in self.EARPDF_TO_YAML_SCRIPTS:
            output = subprocess.run(
                [sys.executable, _get_local_path(script), pdf_path],
                capture_output=True,
                text=True,
            )
            print(script, output.stdout, output.stderr)
            if output.returncode == 0:
                break
        else:
            raise Exception(f"No script could make the YAML of {EAR_pdf_filename}")
        with open(_get_local_path(yaml_filename), "r") as file:
            yaml_content = file.read()
        if review_info:
            yaml_content = (
                yaml_content.rstrip("\n")
                + "\n\n"
                + yaml.safe_dump(
                    {"EAR review": review_info}, sort_keys=False, allow_unicode=True
                )
            )
        elif kept_review:
            yaml_content = yaml_content.rstrip("\n") + "\n" + kept_review
        commit(self.repo, yaml_filename, "Add YAML file", yaml_content)


if __name__ == "__main__":
    parser = ArgumentParser(description="EAR bot!")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--supervisor", action="store_true")
    group.add_argument("--comment", action="store_true")
    group.add_argument("--search", action="store_true")
    group.add_argument("--manual-review", action="store_true")
    group.add_argument("--approve", action="store_true")
    group.add_argument("--merged", action="store_true")
    args = parser.parse_args()
    EARBot = EARBotReviewer()
    if args.supervisor:
        EARBot.find_supervisor()
    elif args.comment:
        EARBot.comment()
    elif args.search:
        EARBot.find_reviewer(scheduled=True)
    elif args.manual_review:
        EARBot.manual_reviewer()
    elif args.approve:
        EARBot.approve_reviewer()
    elif args.merged:
        EARBot.closed_pr()
    else:
        parser.print_help()
        sys.exit(1)
