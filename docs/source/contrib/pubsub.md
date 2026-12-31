# PubSub

`guillotina` provides out of the box pubsub service with redis driver.


## Configuration

```yaml
applications:
- guillotina.contrib.redis
- guillotina.contrib.pubsub
```

Set `G_BROKER_SIGNING_KEY` to a secret of 32 random bytes encoded as hex, shared
by the trusted publishers and subscribers for this deployment. The utility
ignores unsigned messages, so upgrade all participating workers together. The
application does not start without a valid key.
See {doc}`../migration/7.2` when upgrading from an earlier version.

Set `G_REDIS__URL` to a `rediss://` URL with the credentials for the Redis ACL
user when using Redis with authentication and TLS. Use a certificate trusted by
the application. Supply the URL and signing key as deployment secrets.

## Usage

You can subscribe to channels and define who you are so you make sure that you do not receive the message.

Multiple tasks can subscribe to the same channel and `guillotina` will broadcast all the messages to all tasks.

```python
from guillotina.component import get_utility
from guillotina.interfaces import IPubSubUtility


MY_PROCESS_ID = 'me'

async def callback(*, data=None, sender=None):
    ...


util = get_utility(IPubSubUtility)
await util.subscribe('channel_name', MY_PROCESS_ID, callback)
await util.publish('channel_name', MY_PROCESS_ID, 'mydata')

```
