"""
Reply to positive buyer feedback by placing positive feedback on the buyer.

  - Only feedback received after the job was first switched on (no backlog).
  - Positive only. Neutral and negative are recorded as skipped for manual handling.
  - No age limit of our own. If Trade Me refuses (e.g. past its 45-day window),
    the refusal is logged and not retried.
"""
import config
import db
import trademe as tm

NAME = "feedback"
START_KEY = "feedback_start"


def _member_id(log):
    mid = db.get_setting("tm_member_id")
    if not mid:
        me = tm.me()
        mid = str(me.get("MemberId") or "")
        db.set_setting("tm_member_id", mid)
        db.set_setting("tm_nickname", me.get("Nickname") or "")
        log.info(f"Trade Me account: {me.get('Nickname')} (member {mid})")
    return mid


def run(log):
    mode = config.FEEDBACK_MODE
    start = db.get_setting(START_KEY)
    if not start:
        start = db.now()
        db.set_setting(START_KEY, start)
        log.info(f"First run: only feedback after {start} will be answered")
    member = _member_id(log)
    log.info(f"Trade Me {config.TM_ENV}, mode {mode.upper()}, since {start}")

    items = tm.member_feedback(member, "Selling", since=start)
    log.info(f"{len(items)} feedback item(s) since start")
    replied = skipped = failed = seen = 0

    for f in items:
        fid = f.get("FeedbackId")
        if mode != "live":
            log.info("RAW Trade Me feedback item:\n" + db.dumps(f))
        # Ignore feedback we placed ourselves. (IsSeller can't be used: Trade Me sets it
        # true on buyer feedback about our sales, i.e. it means "we were the seller".)
        if str((f.get("FeedbackFrom") or {}).get("MemberId")) == str(member):
            log.info(f"feedback {fid} on listing {f.get('ListingId')}: placed by us, ignored")
            continue
        if db.feedback_get(fid):
            seen += 1
            continue
        ftype = tm.FEEDBACK_TYPES.get(f.get("FeedbackType"), str(f.get("FeedbackType")))
        who = (f.get("FeedbackFrom") or {}).get("Nickname") or "?"
        label = f"feedback {fid} from {who} on listing {f.get('ListingId')} ({ftype})"
        row = dict(feedback_id=fid, listing_id=f.get("ListingId"), purchase_id=f.get("PurchaseId"),
                   buyer=who, their_text=f.get("Text"), date_entered=f.get("DateEntered"))

        if ftype != "Positive":
            log.info(f"{label}: not positive - left for you to handle")
            if mode == "live":
                db.feedback_save(**row, status="skipped", message=f"{ftype} - handle manually")
            skipped += 1
            continue

        if mode != "live":
            log.info(f"{label}: DRY RUN - would place positive feedback on {who}")
            continue

        try:
            res = tm.place_feedback(config.FEEDBACK_TEXT, purchase_id=f.get("PurchaseId"),
                                    listing_id=f.get("ListingId"))
            code = tm.FEEDBACK_STATUS.get(res.get("StatusCode"), res.get("StatusCode"))
            if res.get("Success"):
                db.feedback_save(**row, status="replied", message=f"our feedback id {res.get('FeedbackId')}")
                log.info(f"{label}: REPLIED")
                replied += 1
            elif code in ("AlreadyPlaced", "AlreadyEdited"):
                db.feedback_save(**row, status="already", message=str(code))
                log.info(f"{label}: we had already placed feedback ({code})")
                seen += 1
            else:
                db.feedback_save(**row, status="error", message=f"{code}: {res.get('Description')}")
                log.warn(f"{label}: Trade Me refused - {code}: {res.get('Description')}")
                failed += 1
        except tm.TradeMeError as e:
            db.feedback_save(**row, status="error", message=str(e)[:500])
            log.error(f"{label}: {e}")
            failed += 1

    return (f"{len(items)} received, {replied} replied, {skipped} not positive, {failed} refused, "
            f"{seen} done earlier" + ("" if mode == "live" else " [dry run]"))
