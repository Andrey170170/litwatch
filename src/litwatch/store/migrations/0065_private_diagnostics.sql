-- A4 P1. Old SDK exception strings sometimes include the entire response, possibly truncated.
-- Keep context before private fields, including outcome prefixes (batch recovery and refusal checks),
-- validated outputs, work identities, charges and counts. Safe to repeat after an older writer.
CREATE OR REPLACE FUNCTION pg_temp.private_at(s text) RETURNS integer
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT regexp_instr(s, $re$(?ix)
        (\m|_)((user|account|org|organi[sz]ation|project|workspace)[\s_-]?id
        |openai-(organization|project)|anthropic-workspace
        |(proxy[\s_-]?)?authorization|(x[\s_-]?)?api[\s_-]?key
        |(access|refresh|auth|api|bearer|id)[\s_-]?token|cookie|set-cookie)\M[\\'"\s]*([:=]|,\s*[\\'"])
        |(^|["'{,:;]|_)\s*(token|password|secret)\M[\\'"\s]*[:=]
        |\m(token|password|secret)\s*=
        |\m(user|account|org|organi[sz]ation|project|workspace)[_-]id\s+\S
        |\mbearer\s+\S
        |\msk-[\w-]{8,}
        |(?:\m[a-z][a-z0-9+.-]*:)?//[^\s/]*@
        |(?<=response[ ]failed:[ ])\{
        |(?<=Error[ ]code:[ ][0-9]{3})[ ]-
        |\m(PermissionDenied|Authentication|NotFound|UnprocessableEntity|BadRequest|APIStatus|RateLimit|API|Conflict)Error:(?![ ]Error[ ]code:[ ][0-9]{3})
        |\m((proj|org)[_-][a-z0-9_-]{5,}|acct[_-][a-z0-9_-]+)
        |https?%(25)*3a%(25)*2f
        |([?&]|%(25)*(3f|26))(x-amz-[\w-]+|x-goog-[\w-]+
          |(user|account|org|organi[sz]ation|project|workspace)[\s_-]?id
          |openai-(organization|project)|anthropic-workspace
          |(proxy[\s_-]?)?authorization|(x[\s_-]?)?api[\s_-]?key
          |(access|refresh|auth|api|bearer|id)[\s_-]?token|cookie|set-cookie
          |signature|sig|token|key|secret|password|awsaccesskeyid)(=|%(25)*3d)
    $re$)
$$;

CREATE OR REPLACE FUNCTION pg_temp.private_detail(s text) RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT pg_temp.private_at(s) > 0
$$;

-- Match core.privacy.deep_failure even for service messages with no labelled secret.
CREATE OR REPLACE FUNCTION pg_temp.deep_failure(s text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT CASE
        WHEN split_part(s, ':', 1) = 'not running on the ChatGPT subscription'
            THEN 'not running on the ChatGPT subscription'
        WHEN s IN ('cell budget exhausted', 'cell budget exhausted without an answer',
            'cell budget exhausted without a submit', 'the finder stopped without answering',
            'the model stopped without submitting', 'the find gave no answer', 'no valid card')
            OR s ~ '^wall clock of [0-9]+ minutes exceeded$' THEN s
        WHEN s ~ '^the deep service refused the find: [0-9]{3}\M'
            THEN substring(s FROM '^the deep service refused the find: [0-9]{3}')
        WHEN starts_with(s, 'the deep service returned a find litwatch cannot read')
            THEN 'the deep service returned a find litwatch cannot read'
        WHEN s ~* 'usage limit reached|quota exceeded' THEN 'usage limit reached'
        ELSE 'Deep job failed' END
$$;

CREATE OR REPLACE FUNCTION pg_temp.safe_detail(s text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT CASE WHEN starts_with(s, 'FindError: ') THEN 'FindError: ' ||
            pg_temp.deep_failure(substr(s, length('FindError: ') + 1))
        WHEN pos > 0 AND s ~* $re$(?x)(\m|_)(provider:|account:|
              (user|account|org|organi[sz]ation|project|workspace)[\s_-]?id\M|
              openai-(organization|project)\M|anthropic-workspace\M)$re$
        THEN coalesce(substring(s FROM $re$(?x)^(
                (?:provider|account|refused|timeout|invalid|serve[ ]stopped[ ]while[ ]it[ ]ran):
                |(?:classify|analyse|judge|check|area_check|field_grade|brief|writer)
                 [ ]refused[ ][1-5][0-9]{2}\M)$re$) || ' ', '')
          || coalesce('HTTP ' || substring(left(s, pos - 1) FROM '\m(?:HTTP |Error code: )([1-5][0-9]{2})\M') || ' ', '')
          || '[private detail withheld]'
        WHEN pos > 0 THEN split_part(left(s, pos - 1), '{', 1)
        || '[private detail withheld]' ELSE s END
    FROM (SELECT pg_temp.private_at(s) AS pos) p
$$;

-- A command's progress can include an evaluation record encoded as a JSON line. The CLI
-- needs the line, including the paper identity and its cost, to resume without resending.
CREATE OR REPLACE FUNCTION pg_temp.safe_line(s text) RETURNS text
LANGUAGE plpgsql STRICT AS $$
DECLARE
    record_body jsonb := s::jsonb;
    k text;
BEGIN
    FOREACH k IN ARRAY ARRAY['error', 'detail'] LOOP
        IF pg_temp.private_detail(record_body->>k) THEN
            record_body := jsonb_set(record_body, ARRAY[k],
                                     to_jsonb(pg_temp.safe_detail(record_body->>k)));
        END IF;
    END LOOP;
    RETURN CASE WHEN record_body = s::jsonb THEN s ELSE record_body::text END;
END
$$;

CREATE OR REPLACE FUNCTION pg_temp.safe_result(v jsonb) RETURNS jsonb
LANGUAGE plpgsql STRICT AS $$
BEGIN
    -- Only inspect decoded strings. A JSON escape can hide the start of a field name.
    CASE jsonb_typeof(v)
        WHEN 'array' THEN
            IF jsonb_array_length(v) = 2 AND jsonb_typeof(v->0) = 'string'
               AND pg_temp.private_detail((v->>0) || ':')
               AND NOT pg_temp.private_detail(v->>0) THEN
                RETURN '["[private detail withheld]", "[private detail withheld]"]'::jsonb;
            END IF;
            RETURN coalesce((SELECT jsonb_agg(pg_temp.safe_result(value) ORDER BY ordinality)
                    FROM jsonb_array_elements(v) WITH ORDINALITY), '[]');
        WHEN 'object' THEN
            IF v->>'type' = 'review' AND coalesce(v->>'error', '') <> '' THEN
                v := jsonb_set(v, '{error}', '"Review failed"');
            END IF;
            RETURN coalesce((SELECT jsonb_object_agg(key, pg_temp.safe_result(value))
                FROM jsonb_each(v) WHERE NOT pg_temp.private_detail(key || ':')), '{}');
        WHEN 'string' THEN RETURN to_jsonb(pg_temp.safe_detail(v #>> '{}'));
        ELSE RETURN v;
    END CASE;
END
$$;

-- Preserve step state, publication data and link counts. Only messages are diagnostics.
CREATE OR REPLACE FUNCTION pg_temp.safe_progress(body jsonb) RETURNS jsonb
LANGUAGE sql STRICT AS $$
    SELECT CASE
        WHEN jsonb_typeof(body->'say') = 'string'
        THEN jsonb_set(body, '{say}', to_jsonb(pg_temp.safe_detail(body->>'say')))
        WHEN jsonb_typeof(body->'failed') = 'string'
        THEN jsonb_set(body, '{failed}', to_jsonb(pg_temp.deep_failure(body->>'failed')))
        WHEN body ? 'to' AND pg_input_is_valid(body->>'line', 'jsonb')
        THEN jsonb_set(body, '{line}', to_jsonb(pg_temp.safe_line(body->>'line')))
        ELSE body END
$$;

CREATE OR REPLACE FUNCTION pg_temp.safe_completion(result jsonb) RETURNS jsonb
LANGUAGE sql STRICT AS $$
    SELECT CASE WHEN jsonb_typeof(result) = 'array' THEN coalesce(
        (SELECT jsonb_agg(pg_temp.safe_progress(value) ORDER BY ordinality)
         FROM jsonb_array_elements(result) WITH ORDINALITY), '[]')
        ELSE result END
$$;

-- Service notes used to quote the exception when a review or its revision failed.
CREATE OR REPLACE FUNCTION pg_temp.safe_notes(notes jsonb) RETURNS jsonb
LANGUAGE plpgsql STRICT AS $$
DECLARE
    n jsonb;
    message text;
    link text;
    revision constant text := ' It is a revision: the reviews on record are of the drafts before it.';
    stopped constant text := 'The revision that should have followed was not made';
    kept jsonb := '[]';
BEGIN
    IF jsonb_typeof(notes) <> 'array' THEN RETURN notes; END IF;
    FOR n IN SELECT value FROM jsonb_array_elements(notes) LOOP
        IF n->>'source' = 'service' THEN
            message := n->>'note';
            IF starts_with(message, 'The read was not reviewed:') THEN
                n := jsonb_set(n, '{note}', to_jsonb('The read was not reviewed.' ||
                    CASE WHEN right(message, length(revision)) = revision THEN revision ELSE '' END));
            ELSIF strpos(message, stopped || ':') > 0 THEN
                n := jsonb_set(n, '{note}', to_jsonb(split_part(message, stopped || ':', 1)
                    || stopped || '.'));
            END IF;
            IF pg_temp.private_detail(n->>'note') THEN
                n := jsonb_set(n, '{note}', to_jsonb(pg_temp.safe_detail(n->>'note')));
            END IF;
        ELSIF n->>'source' = 'model' AND pg_temp.private_detail(n->>'note') THEN
            -- Match core.privacy.model_note. Replace longer links first when one is
            -- a prefix of another, so a repeated query cannot leave a private tail.
            message := n->>'note';
            FOR link IN SELECT m[1] FROM regexp_matches(message,
                    $re$(?x)
                    (?: https?(?:://|%(?:25)*3a%(?:25)*2f) | //
                      | (?:(?<![^\s<>"'(])[^\s<>"(]*)?(?:[?&]|%(?:25)*(?:3f|26)) )
                    [^\s<>"]+(?<![.,;!?)\]'])
                    $re$, 'gi') AS m
                    WHERE pg_temp.private_detail(m[1]) ORDER BY length(m[1]) DESC LOOP
                message := replace(message, link, '[private detail withheld]');
            END LOOP;
            message := regexp_replace(message, $re$(?ix)\m(?:set-)?cookie[ \t]*:[ \t]*
                [^\s=;,:"]+[ \t]*=[ \t]*(?:"[^"\r\n]*"|[^\s;,"]*)(?<![.!?)])
                (?:;[ \t]*[^\s=;,:"]+[ \t]*=[ \t]*(?:"[^"\r\n]*"|[^\s;,"]*)(?<![.!?)]))*
                $re$, '[private detail withheld]', 'g');
            message := regexp_replace(message, $re$(?ix)\m
                (?:(?:proxy-)?authorization\s*:\s*(?:basic|bearer)\s+|
                (?:x-|zotero-)?api[-_]key\s*[:=]\s*)[\w.+/~-]+=*(?<!\.)
                $re$, '[private detail withheld]', 'g');
            n := jsonb_set(n, '{note}', to_jsonb(message));
        END IF;
        IF pg_temp.private_detail(n->>'url') THEN n := n - 'url'; END IF;
        kept := kept || jsonb_build_array(n);
    END LOOP;
    RETURN kept;
END
$$;

-- Old usage labels were copied from the provider. Keep all numerical fields, configured
-- model identity, routing and reuse links. Match the SDK label policy on replay.
CREATE OR REPLACE FUNCTION pg_temp.safe_usage(u jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    k text;
    v text;
BEGIN
    FOREACH k IN ARRAY ARRAY['generation_id','provider','service_tier'] LOOP
        v := u->>k;
        IF v IS NULL THEN CONTINUE; END IF;
        IF length(v) > 128
           OR v ~* '(^|[_. /:-])(user|acct|account|org|organi[sz]ation|proj(ect)?|workspace|tenant|key|sk|token|bearer|secret)(id)?([_. /:-]|$)'
           OR (k = 'generation_id' AND v !~ '^(msg_|resp_|gen-)[a-zA-Z0-9_-]+$')
           OR (k = 'provider' AND v !~ '^[A-Za-z0-9][a-zA-Z0-9_./-]*( [A-Z0-9][a-zA-Z0-9_./-]*)*( \([a-zA-Z0-9_.-]+\))?$')
           OR (k = 'service_tier' AND v NOT IN ('auto','default','flex','scale','priority','fast','ultrafast','standard','batch'))
        THEN u := u - k; END IF;
    END LOOP;
    RETURN u;
END
$$;

-- The old adapters could keep a complete provider error envelope as refusal
-- prose. Its message and metadata are opaque even when no field names an account.
CREATE OR REPLACE FUNCTION pg_temp.safe_reply(detail text, reply text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN detail LIKE 'refused%' AND reply ~ '^\s*\{.*"(metadata|code)"\s*:'
           THEN '[private detail withheld]' ELSE pg_temp.safe_detail(reply) END
$$;

UPDATE inference_calls SET error = pg_temp.safe_detail(error),
    reply = pg_temp.safe_reply(error, reply), usage = pg_temp.safe_usage(usage)
WHERE pg_temp.private_detail(error) OR reply IS DISTINCT FROM pg_temp.safe_reply(error, reply)
    OR usage IS DISTINCT FROM pg_temp.safe_usage(usage);
UPDATE provider_observations SET account_error = pg_temp.safe_detail(account_error)
WHERE pg_temp.private_detail(account_error);
UPDATE work_items SET error = pg_temp.safe_detail(error), result = pg_temp.safe_completion(result)
WHERE error IS DISTINCT FROM pg_temp.safe_detail(error)
    OR result IS DISTINCT FROM pg_temp.safe_completion(result);
UPDATE work_results SET body = pg_temp.safe_progress(body)
WHERE body IS DISTINCT FROM pg_temp.safe_progress(body);
UPDATE work_items SET scope = jsonb_set(scope, '{error}',
    to_jsonb(pg_temp.safe_detail(scope->>'error')))
WHERE kind = 'settle' AND pg_temp.private_detail(scope->>'error');
UPDATE runs SET error = pg_temp.safe_detail(error), intake = pg_temp.safe_result(intake)
WHERE pg_temp.private_detail(error) OR intake IS DISTINCT FROM pg_temp.safe_result(intake);
UPDATE jobs SET error = pg_temp.safe_detail(error) WHERE pg_temp.private_detail(error);
UPDATE step_failures SET last_error = pg_temp.safe_detail(last_error)
WHERE pg_temp.private_detail(last_error);
-- A completed Deep job can supply the same opaque error to the attempt, card and pass.
-- Match those copies before changing the attempt. Other pass errors include archive waits.
WITH failures AS (
    SELECT id, paper_id, pass_id, error, pg_temp.deep_failure(error) AS summary
    FROM deep_attempts
    WHERE job_id IS NOT NULL AND failure IS NOT NULL AND usage IS NOT NULL
      AND NOT starts_with(error, 'the deep service returned a job litwatch cannot store:')
      AND error <> pg_temp.deep_failure(error)
), cards AS (
    UPDATE deep_cards c SET error = f.summary
    FROM failures f WHERE c.paper_id = f.paper_id AND c.error = f.error
), passes AS (
    UPDATE fulltext_passes p SET last_error = f.summary
    FROM failures f WHERE p.id = f.pass_id AND p.last_error = f.error
)
UPDATE deep_attempts a SET error = f.summary FROM failures f WHERE a.id = f.id;
UPDATE fulltext_passes SET last_error = pg_temp.safe_detail(last_error)
WHERE pg_temp.private_detail(last_error);
UPDATE digests SET error = pg_temp.safe_detail(error) WHERE pg_temp.private_detail(error);
UPDATE deep_attempts SET error = pg_temp.safe_detail(error), trace = pg_temp.safe_result(trace),
    reviews = pg_temp.safe_result(reviews), usage = pg_temp.safe_result(usage)
WHERE pg_temp.private_detail(error) OR trace IS DISTINCT FROM pg_temp.safe_result(trace)
    OR reviews IS DISTINCT FROM pg_temp.safe_result(reviews)
    OR usage IS DISTINCT FROM pg_temp.safe_result(usage);
UPDATE deep_cards SET error = pg_temp.safe_detail(error), stats = pg_temp.safe_result(stats)
WHERE pg_temp.private_detail(error) OR stats IS DISTINCT FROM pg_temp.safe_result(stats);
UPDATE deep_cards SET card = jsonb_set(card, '{process_notes}', pg_temp.safe_notes(card->'process_notes'))
WHERE card->'process_notes' IS DISTINCT FROM pg_temp.safe_notes(card->'process_notes');
UPDATE integration_cursors SET last_error = pg_temp.safe_detail(last_error),
    setup_error = pg_temp.safe_detail(setup_error)
WHERE pg_temp.private_detail(last_error) OR pg_temp.private_detail(setup_error);
UPDATE eval_results SET error = pg_temp.safe_detail(error), grade_error = pg_temp.safe_detail(grade_error)
WHERE pg_temp.private_detail(error) OR pg_temp.private_detail(grade_error);
