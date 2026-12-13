-- 0035: a booking's own meeting link.
--
-- Forward-only. Apply once, after 0034, as the database owner. Apply it before deploying code that reads these
-- columns: every booking email is loaded with the same query.
--
--     * bookings: meeting_url, the link for this booking alone, with the same check as businesses.meeting_link.
--     * bookings: meeting_event_id, the meeting provider's identifier of the event, used to move or delete it.
--     Both are NULL for every existing booking. Nothing writes them yet.
--
-- The API role already reads and updates bookings, so no grant changes.
--
-- Everything, including the ledger row, is in one DO block, so it succeeds or fails together whichever tool
-- applies the file.

DO $$
BEGIN
    ALTER TABLE bookings
        ADD COLUMN meeting_url      text
            CONSTRAINT bookings_meeting_url
            CHECK (meeting_url IS NULL OR (meeting_url ~ '^https://' AND length(meeting_url) <= 500)),
        ADD COLUMN meeting_event_id text
            CONSTRAINT bookings_meeting_event_id
            CHECK (meeting_event_id IS NULL OR length(meeting_event_id) BETWEEN 1 AND 1024);

    INSERT INTO schema_migrations (version) VALUES ('0035_booking_meeting_link');
END
$$;
