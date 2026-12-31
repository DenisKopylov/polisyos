"""Check the semantics of advisory review locks in two sessions of one person."""

import asyncio
from polisyos.runtime.http.services.review_collaboration import ReviewCollaborationHub


class Tab:
    def __init__(self):
        self.records = []

    async def send_json(self, data):
        self.records.append(data)

    async def close(self, code=1000, reason=None):
        pass


async def run():
    hub = ReviewCollaborationHub()
    review = "run:example:governance"
    tabs = {}
    for key, person in (("A", "alice"), ("B", "alice"), ("C", "chen")):
        tab = Tab()
        session = hub.build_session(
            channel="review.lock", display_name=person, participant_id=person,
            review_id=review, run_id="example"
        )
        tabs[key] = tab, session
        await hub.dispatch(await hub.register(tab, session))
    for who, operation in [
        ("A", "acquire"), ("C", "renew"), ("B", "renew"), ("A", "release"),
        ("B", "release"), ("A", "renew"),
    ]:
        tab, session = tabs[who]
        await hub.dispatch(await hub.handle_message(
            session, {"type": "lock." + operation}, websocket=tab
        ))
        state = hub._locks.get(review)
        owner = [k for k, (_, s) in tabs.items() if state and s.session_id == state.session_id]
        receivers = [k for k, (socket, s) in tabs.items()
                     if (socket.records[-1].get("lock") or {}).get("participant_id") == s.participant_id]
        print(who, operation, "owner:", owner, "same identity:", receivers)


if __name__ == "__main__":
    asyncio.run(run())
