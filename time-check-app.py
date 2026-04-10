import os
import threading
from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError

load_dotenv()

SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
SLACK_APP_TOKEN = os.getenv("SLACK_APP_TOKEN")
THRESHOLD_MINUTES = int(os.getenv("THRESHOLD_MINUTES", "10"))

# 채널:유저 매핑 파싱
CHANNEL_USER_MAP_RAW = os.getenv("CHANNEL_USER_MAP", "")

CHANNEL_USER_MAP = {}
for pair in CHANNEL_USER_MAP_RAW.split(","):
    if ":" in pair:
        channel, user = pair.split(":", 1)
        CHANNEL_USER_MAP[channel.strip()] = user.strip()

if not SLACK_BOT_TOKEN or not SLACK_APP_TOKEN or not CHANNEL_USER_MAP:
    raise ValueError("환경변수 확인 필요: SLACK_BOT_TOKEN, SLACK_APP_TOKEN, CHANNEL_USER_MAP")

app = App(token=SLACK_BOT_TOKEN)

message_states = {}
state_lock = threading.Lock()


def is_thread_reply(event: dict) -> bool:
    ts = event.get("ts")
    thread_ts = event.get("thread_ts")
    return bool(thread_ts) and thread_ts != ts


def safe_add_reaction(client, channel: str, ts: str, emoji_name: str):
    try:
        client.reactions_add(channel=channel, timestamp=ts, name=emoji_name)
    except SlackApiError as e:
        if e.response.get("error") != "already_reacted":
            raise


def safe_remove_reaction(client, channel: str, ts: str, emoji_name: str):
    try:
        client.reactions_remove(channel=channel, timestamp=ts, name=emoji_name)
    except SlackApiError as e:
        if e.response.get("error") not in ("no_reaction", "message_not_found", "not_reactable"):
            raise


def set_single_reaction(client, channel: str, ts: str, emoji_name: str):
    for name in ("white_check_mark", "x", "grey_question"):
        if name != emoji_name:
            safe_remove_reaction(client, channel, ts, name)
    safe_add_reaction(client, channel, ts, emoji_name)


def send_dm(client, user_id: str, text: str):
    try:
        resp = client.conversations_open(users=user_id)
        dm_channel_id = resp["channel"]["id"]
        client.chat_postMessage(channel=dm_channel_id, text=text)
    except Exception as e:
        app.logger.exception(f"send_dm error | user_id={user_id}, error={e}")


def get_user_for_channel(channel: str):
    return CHANNEL_USER_MAP.get(channel)


def get_message_author_and_link(client, channel: str, ts: str):
    try:
        history_resp = client.conversations_history(
            channel=channel,
            latest=ts,
            inclusive=True,
            limit=1,
        )
        messages = history_resp.get("messages", [])
        user_id = None

        if messages:
            user_id = messages[0].get("user")

        permalink_resp = client.chat_getPermalink(channel=channel, message_ts=ts)
        permalink = permalink_resp.get("permalink")

        author = f"<@{user_id}>" if user_id else "알 수 없음"
        return author, permalink

    except Exception as e:
        app.logger.exception(f"get_message_author_and_link error | channel={channel}, ts={ts}, error={e}")
        return "알 수 없음", None


def timeout_check(channel: str, parent_ts: str):
    parent_key = f"{channel}:{parent_ts}"

    with state_lock:
        state = message_states.get(parent_key)
        if not state or state["final_status"] is not None:
            return

        if state["reply_count"] == 0:
            state["final_status"] = "timeout_x"

    try:
        set_single_reaction(app.client, channel, parent_ts, "x")

        user_id = get_user_for_channel(channel)
        if user_id:
            author, permalink = get_message_author_and_link(app.client, channel, parent_ts)
            dm_text = (
                "[TIMEOUT] 자리비움 시간초과 이슈\n"
                f"작성자: {author}\n"
                f"링크: {permalink or '링크 조회 실패'}"
            )
            send_dm(app.client, user_id, dm_text)

    except Exception as e:
        app.logger.exception(f"timeout_check error: {e}")


def start_timer(channel: str, parent_ts: str):
    timer = threading.Timer(
        THRESHOLD_MINUTES * 60,
        timeout_check,
        args=(channel, parent_ts),
    )
    timer.daemon = True
    timer.start()
    return timer


@app.event("message")
def handle_message_events(body, event, client, logger):
    try:
        channel = event.get("channel")
        ts = event.get("ts")
        subtype = event.get("subtype")
        bot_id = event.get("bot_id")

        if not channel or not ts:
            return

        # 등록된 채널만 처리
        if channel not in CHANNEL_USER_MAP:
            return

        # 봇 메시지 제외
        if subtype is not None or bot_id is not None:
            return

        # 원본 메시지
        if not is_thread_reply(event):
            parent_key = f"{channel}:{ts}"

            with state_lock:
                if parent_key in message_states:
                    return

                timer = start_timer(channel, ts)
                message_states[parent_key] = {
                    "channel": channel,
                    "parent_ts": ts,
                    "reply_count": 0,
                    "timer": timer,
                    "final_status": None,
                }

            logger.info(f"[TRACK] {parent_key}")
            return

        # 댓글 처리
        thread_ts = event.get("thread_ts")
        parent_key = f"{channel}:{thread_ts}"

        with state_lock:
            state = message_states.get(parent_key)
            if not state:
                return

            state["reply_count"] += 1
            reply_count = state["reply_count"]
            final_status = state["final_status"]

            if final_status == "multi_reply_question":
                return

            if reply_count >= 2:
                state["final_status"] = "multi_reply_question"
                if state["timer"]:
                    state["timer"].cancel()
            elif reply_count == 1 and final_status is None:
                state["final_status"] = "ontime_check"
                if state["timer"]:
                    state["timer"].cancel()
            else:
                return

        user_id = get_user_for_channel(channel)

        if reply_count >= 2:
            set_single_reaction(client, channel, thread_ts, "grey_question")
            if user_id:
                author, permalink = get_message_author_and_link(client, channel, thread_ts)
                dm_text = (
                    "[ALERT] 자리비움 댓글초과 이슈\n"
                    f"작성자: {author}\n"
                    f"링크: {permalink or '링크 조회 실패'}"
                )
                send_dm(client, user_id, dm_text)
            logger.info(f"[QUESTION] {parent_key}")

        elif reply_count == 1:
            set_single_reaction(client, channel, thread_ts, "white_check_mark")
            logger.info(f"[CHECK] {parent_key}")

    except Exception as e:
        logger.exception(f"handle_message_events error: {e}")


if __name__ == "__main__":
    SocketModeHandler(app, SLACK_APP_TOKEN).start()