from procrastinate.contrib.django import app
from .services import deliver_one


@app.task(queue="delivery", pass_context=True)
def deliver_business(context, business_id: str):
    # A stop (a deploy) lets the send in hand finish and starts no other: the worker flags the job at once
    # (--shutdown-graceful-timeout=0) and the sweep offers the rest again.
    for _ in range(100):
        if context.should_abort() or not deliver_one(business_id):
            break
