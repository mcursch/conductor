"""Thin Linear GraphQL client.

The orchestrator performs all Linear writes deterministically through this
client rather than trusting an agent to call MCP tools — issue creation and
state transitions must happen exactly once.
"""

from __future__ import annotations

import httpx

API_URL = "https://api.linear.app/graphql"


class LinearError(RuntimeError):
    pass


class LinearClient:
    def __init__(self, api_key: str):
        # Personal API keys are sent as-is in the Authorization header.
        self._client = httpx.Client(
            base_url=API_URL,
            headers={"Authorization": api_key, "Content-Type": "application/json"},
            timeout=30,
        )

    def _gql(self, query: str, variables: dict | None = None) -> dict:
        resp = self._client.post("", json={"query": query, "variables": variables or {}})
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("errors"):
            raise LinearError(str(payload["errors"]))
        return payload["data"]

    def viewer(self) -> dict:
        return self._gql("query { viewer { id name email } }")["viewer"]

    def team(self, team_key: str) -> dict:
        """Return {id, key, name, states: {todo, in_progress, in_review, done}}."""
        data = self._gql(
            """
            query($key: String!) {
              teams(filter: { key: { eq: $key } }) {
                nodes {
                  id key name
                  states { nodes { id name type position } }
                }
              }
            }
            """,
            {"key": team_key},
        )
        nodes = data["teams"]["nodes"]
        if not nodes:
            raise LinearError(f"No Linear team with key '{team_key}'")
        team = nodes[0]
        states = team["states"]["nodes"]

        def first_of(type_: str):
            matching = sorted(
                (s for s in states if s["type"] == type_), key=lambda s: s["position"]
            )
            return matching[0]["id"] if matching else None

        in_review = next(
            (s["id"] for s in states if s["type"] == "started" and "review" in s["name"].lower()),
            None,
        )
        return {
            "id": team["id"],
            "key": team["key"],
            "name": team["name"],
            "states": {
                "todo": first_of("unstarted"),
                "in_progress": first_of("started"),
                "in_review": in_review or first_of("started"),
                "done": first_of("completed"),
            },
        }

    def create_project(
        self, team_id: str, name: str, description: str = "", content: str = ""
    ) -> dict:
        # Linear caps project `description` at 255 chars. The long-form summary
        # belongs in `content` (markdown body), which has no such limit.
        desc = description or ""
        if len(desc) > 255:
            desc = desc[:254] + "…"
        input_: dict = {"teamIds": [team_id], "name": name[:255], "description": desc}
        if content:
            input_["content"] = content
        data = self._gql(
            """
            mutation($input: ProjectCreateInput!) {
              projectCreate(input: $input) {
                success
                project { id name url }
              }
            }
            """,
            {"input": input_},
        )
        result = data["projectCreate"]
        if not result["success"]:
            raise LinearError(f"projectCreate failed for '{name}'")
        return result["project"]

    def create_issue(
        self, team_id: str, title: str, description: str, project_id: str | None = None
    ) -> dict:
        input_: dict = {"teamId": team_id, "title": title, "description": description}
        if project_id:
            input_["projectId"] = project_id
        data = self._gql(
            """
            mutation($input: IssueCreateInput!) {
              issueCreate(input: $input) {
                success
                issue { id identifier url }
              }
            }
            """,
            {"input": input_},
        )
        result = data["issueCreate"]
        if not result["success"]:
            raise LinearError(f"issueCreate failed for '{title}'")
        return result["issue"]

    def set_issue_state(self, issue_id: str, state_id: str | None) -> None:
        if not state_id:
            return
        self._gql(
            """
            mutation($id: String!, $input: IssueUpdateInput!) {
              issueUpdate(id: $id, input: $input) { success }
            }
            """,
            {"id": issue_id, "input": {"stateId": state_id}},
        )

    def delete_issue(self, issue_id: str) -> None:
        self._gql(
            "mutation($id: String!) { issueDelete(id: $id) { success } }",
            {"id": issue_id},
        )

    def delete_project(self, project_id: str) -> None:
        self._gql(
            "mutation($id: String!) { projectDelete(id: $id) { success } }",
            {"id": project_id},
        )

    def comment(self, issue_id: str, body: str) -> None:
        self._gql(
            """
            mutation($input: CommentCreateInput!) {
              commentCreate(input: $input) { success }
            }
            """,
            {"input": {"issueId": issue_id, "body": body}},
        )
