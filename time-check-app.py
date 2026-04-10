import os
import threading
from decimal import Decimal
from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError

load_dotenv()

SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
SLACK_APP_TOKEN = os.getenv("SLACK_APP_TOKEN")
TARGET_CHANNEL_ID = os.getenv("TARGET_CHANNEL_ID")
ALERT_USER_ID = os.getenv("ALERT_USER_ID")
THRESHOLD_MINUTES = int(os.getenv("THRESHOLD_MINUTES", "10"))

if not SLACK_BOT_TOKEN or not SLACK_APP_TOKEN or not TARGET_CHANNEL_ID or not ALERT_USER_ID:
    raise ValueError(
        "환경변수 확인 필요: SLACK_BOT_TOKEN, SLACK_APP_TOKEN, TARGET_CHANNEL_ID, ALERT_USER_ID"
    )

app = App(token=SLACK_BOT_TOKEN)

# parent_key = f"{channel}:{parent_ts}"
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
        error_code = e.response.get("error")
        # 이미 있으면 무시
        if error_code != "already_reacted":
            raise


def safe_remove_reaction(client, channel: str, ts: str, emoji_name: str):
    try:
        client.reactions_remove(channel=channel, timestamp=ts, name=emoji_name)
    except SlackApiError as e:
        error_code = e.response.get("error")
        # 없으면 무시
        if error_code not in ("no_reaction", "message_not_found", "not_reactable"):
            raise


def set_single_reaction(client, channel: str, ts: str, emoji_name: str):
    # 우리가 관리하는 이모지만 정리
    for name in ("white_check_mark", "x", "grey_question"):
        if name != emoji_name:
            safe_remove_reaction(client, channel, ts, name)

    safe_add_reaction(client, channel, ts, emoji_name)


def send_dm(client, user_id: str, text: str):
    # conversations.open 으로 DM 채널 열고 chat.postMessage 전송
    resp = client.conversations_open(users=user_id)
    dm_channel_id = resp["channel"]["id"]
    client.chat_postMessage(channel=dm_channel_id, text=text)


def timeout_check(channel: str, parent_ts: str):
    parent_key = f"{channel}:{parent_ts}"

    with state_lock:
        state = message_states.get(parent_key)
        if not state:
            return

        # 이미 최종 처리된 상태면 종료
        if state["final_status"] is not None:
            return

        # 10분 내 댓글이 0개면 x + DM
        if state["reply_count"] == 0:
            state["final_status"] = "timeout_x"

    # Slack API 호출은 lock 밖에서
    try:
        set_single_reaction(app.client, channel, parent_ts, "x")
        send_dm(app.client, ALERT_USER_ID, "자리비움 시간초과 이슈")
    except Exception as e:
        app.logger.exception(f"timeout_check error: {e}")


def start_timer(channel: str, parent_ts: str):
    timer = threading.Timer(THRESHOLD_MINUTES * 60, timeout_check, args=(channel, parent_ts))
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

        # 대상 채널만
        if channel != TARGET_CHANNEL_ID:
            return

        # 봇/시스템 메시지 제외
        if subtype is not None or bot_id is not None:
            return

        # 1) 원본 메시지 등록 -> 타이머 시작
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
                    "final_status": None,   # None | ontime_check | timeout_x | multi_reply_question
                }

            logger.info(f"tracked parent message | {parent_key}")
            return

        # 2) 스레드 댓글 처리
        thread_ts = event.get("thread_ts")
        parent_key = f"{channel}:{thread_ts}"

        with state_lock:
            state = message_states.get(parent_key)
            if not state:
                # 봇 실행 전에 있었던 메시지/재시작 후 상태유실 케이스는 무시
                return

            state["reply_count"] += 1
            reply_count = state["reply_count"]
            final_status = state["final_status"]

            # 이미 최종이 question이면 더 볼 필요 없음
            if final_status == "multi_reply_question":
                return

            # 댓글 2개 이상이면 question + DM
            if reply_count >= 2:
                state["final_status"] = "multi_reply_question"
                timer = state.get("timer")
                if timer:
                    timer.cancel()
            # 첫 댓글이면 아직 x/question 아닌 경우 check
            elif reply_count == 1 and final_status is None:
                state["final_status"] = "ontime_check"
                timer = state.get("timer")
                if timer:
                    timer.cancel()
            else:
                return

        # Slack API 호출은 lock 밖에서
        if reply_count >= 2:
            set_single_reaction(client, channel, thread_ts, "grey_question")
            send_dm(client, ALERT_USER_ID, "자리비움 댓글초과 이슈")
            logger.info(f"question reaction added | {parent_key}")
        elif reply_count == 1:
            set_single_reaction(client, channel, thread_ts, "white_check_mark")
            logger.info(f"check reaction added | {parent_key}")

    except Exception as e:
        logger.exception(f"handle_message_events error: {e}")


if __name__ == "__main__":
    SocketModeHandler(app, SLACK_APP_TOKEN).start()