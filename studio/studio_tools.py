"""Pocket Game Studio tools for the handheld's Constellation clients."""

from uuid import UUID
from heapq import nlargest


REQUEST_ID = {"type": "string", "description": "A new UUID. Reuse it only to retry this exact request."}
TEXT = {"type": "string", "minLength": 1, "maxLength": 1200}
VERSION = {"type": "integer", "minimum": 1}


def recent_feedback(rows, version, limit):
    """Give the selected build's open notes to agents, keeping the player's priority first."""
    open_notes = (row for row in rows if row["version"] == version
                  and row["status"] != "released" and row.get("released") is None)
    return nlargest(limit, open_notes, key=lambda row: (row["next"], row["created"], row["id"]))


def validate_arguments(value, schema, path="arguments"):
    """Validate the JSON types actually advertised by our tool contracts."""
    kind = schema.get("type")
    valid = {"object": isinstance(value, dict), "array": isinstance(value, list),
             "string": isinstance(value, str), "integer": type(value) is int,
             "boolean": type(value) is bool, "number": type(value) in (int, float)}
    if kind in valid and not valid[kind]:
        raise ValueError(f"{path} must be {kind}.")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path} must be one of the advertised choices.")
    if kind == "object" and "properties" in schema:
        properties = schema["properties"]
        if not set(schema.get("required", ())).issubset(value):
            raise ValueError(f"{path} is missing a required field.")
        if schema.get("additionalProperties") is False and set(value) - set(properties):
            raise ValueError(f"{path} includes an unknown field.")
        for name, child in properties.items():
            if name in value:
                validate_arguments(value[name], child, path + "." + name)
    elif kind == "array" and "items" in schema:
        for child in value:
            validate_arguments(child, schema["items"], path + "[]")
    elif kind in ("number", "integer") and "minimum" in schema and value < schema["minimum"]:
        raise ValueError(f"{path} must be at least {schema['minimum']}.")
    elif kind == "string":
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", float("inf")):
            raise ValueError(f"{path} has an invalid length.")


def tool(name, description, properties, read_only=False, *, optional=()):
    return {
        "name": name, "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": [key for key in properties if key not in optional],
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": read_only, "openWorldHint": False, "destructiveHint": False},
    }


TEAM_TOOLS = [
    tool("team_launch", "Assign a specialist a natural-language goal for a game build. Include the intended result and evidence needed. Returns immediately while the player continues chatting.",
         {"version": VERSION, "role": {"type": "string", "maxLength": 48},
          "goal": {"type": "string", "minLength": 1, "maxLength": 6000}, "request_id": REQUEST_ID}),
    tool("team_list", "Find specialist tasks for a game build. Omit version to see recent tasks across games.",
         {"version": VERSION}, True, optional=("version",)),
    tool("team_report", "Read a specialist's current work, report and recorded observations by task ID.",
         {"id": REQUEST_ID}, True),
    tool("team_cancel", "Ask a specialist to stop a task by its task ID.", {"id": REQUEST_ID}),
]
TEAM_NAMES = {entry["name"] for entry in TEAM_TOOLS}


def team_call(studio, name, args):
    if name == "team_release_playthrough":
        raise ValueError("No game-specific campaign pack is installed.")
    if name == "team_release_encounter_review":
        raise ValueError("No game-specific campaign pack is installed.")
    if name == "team_device_check":
        from device_checks import run_check
        return run_check(studio, **args)
    if name == "team_device_result":
        return studio.team.device_qa_result(args["id"])
    if name == "team_device_preview":
        from device_checks import preview_check
        return preview_check(studio, args["id"], args["artifact"], frame=args.get("frame", 0))
    if name == "team_launch":
        return studio.team.launch(**args)
    if name == "team_list":
        version = args.get("version")
        return {"tasks": studio.team.list(version), "device_checks": studio.team.device_qa_list(version)}
    if name == "team_report":
        return studio.team.get(args["id"])
    return studio.team.cancel(args["id"])


TOOLS = [
    tool("arcade_status", "See recent playable builds and the active queue on the handheld.", {}, True),
    tool("arcade_request", "Queue a new game on the handheld. Use only when asked to build a playable game.",
         {"id": REQUEST_ID, "text": TEXT}),
    tool("arcade_feedback", "Save playtest feedback against a specific handheld build.",
         {"id": REQUEST_ID, "version": VERSION, "text": TEXT}),
    tool("arcade_build_next", "Move a feedback note to the front without losing other notes.",
         {"id": REQUEST_ID}),
    tool("arcade_request_status", "Check the outcome of a game request or feedback by its receipt ID.",
         {"id": REQUEST_ID}, True),
    tool("arcade_play_session", "Inspect the native game currently running, including its exact build, save and state.", {}, True),
    tool("arcade_play_evidence", "Read a captured playtest's exact build and game state, with links to both screens and other evidence.",
         {"id": REQUEST_ID}, True),
    tool("arcade_play_feedback", "Attach feedback to captured evidence from the exact build being played.",
         {"id": REQUEST_ID, "version": VERSION, "text": TEXT, "evidence_id": REQUEST_ID}),
] + TEAM_TOOLS


def overview(studio):
    state = studio.state()
    return {
        "builds": [{
            "version": b["version"], "game": b["game"]["title"], "how_to_play": b["game"]["tagline"],
            "release_note": b["note"],
        } for b in state["builds"][:12]],
        "building": sum(t["status"] == "working" for t in state["turns"] + state["feedback"]),
        "queued": sum(t["status"] == "queued" for t in state["turns"] + state["feedback"]),
        "background_building": state["auto"],
    }


def call(studio, name, args):
    schema = next((item["inputSchema"] for item in TOOLS if item["name"] == name), None)
    if schema is None or not isinstance(args, dict):
        raise ValueError("Check the tool name and required arguments.")
    validate_arguments(args, schema)
    if name in TEAM_NAMES:
        return team_call(studio, name, args)
    if name == "arcade_status":
        return overview(studio)
    if name == "arcade_play_session":
        return studio.play_session.request("status")
    if name == "arcade_play_evidence":
        return studio.evidence.get(args["id"])
    if not isinstance(args["id"], str):
        raise ValueError("Use the UUID from the request receipt.")
    identity = str(UUID(args["id"]))
    if name == "arcade_request_status":
        with studio.connect() as db:
            row = db.execute("SELECT status, build_version AS version FROM turns WHERE id=?",
                             (identity,)).fetchone()
            if row is None:
                row = db.execute("SELECT status, released AS version FROM feedback WHERE id=?", (identity,)).fetchone()
        return {"id": identity, **dict(row)} if row else {"id": identity, "status": "unknown"}
    route = {"arcade_request": "/turn", "arcade_feedback": "/feedback", "arcade_play_feedback": "/feedback", "arcade_build_next": "/priority"}[name]
    receipt = studio.submit(route, {**args, "id": identity, "intent": "build"})
    return {"id": identity, **receipt, "accepted": True, "message": "Check the receipt for request status."}
