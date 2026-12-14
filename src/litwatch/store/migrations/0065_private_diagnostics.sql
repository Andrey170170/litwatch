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
        |\m[a-z][a-z0-9+.-]*://[^\s/]*@
        |[?&](x-amz-[\w-]+|x-goog-[\w-]+|signature|sig|token|key|awsaccesskeyid)=
    $re$)
$$;

CREATE OR REPLACE FUNCTION pg_temp.private_detail(s text) RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT pg_temp.private_at(s) > 0
$$;

CREATE OR REPLACE FUNCTION pg_temp.safe_detail(s text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT CASE WHEN pos > 0 THEN split_part(left(s, pos - 1), '{', 1)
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
    IF NOT pg_temp.private_detail(v::text) THEN RETURN v; END IF;
    CASE jsonb_typeof(v)
        WHEN 'array' THEN
            IF jsonb_array_length(v) = 2 AND jsonb_typeof(v->0) = 'string'
               AND pg_temp.private_detail((v->>0) || ':')
               AND NOT pg_temp.private_detail(v->>0) THEN
                RETURN '["[private detail withheld]", "[private detail withheld]"]'::jsonb;
            END IF;
            RETURN (SELECT jsonb_agg(pg_temp.safe_result(value) ORDER BY ordinality)
                    FROM jsonb_array_elements(v) WITH ORDINALITY);
        WHEN 'object' THEN
            RETURN coalesce((SELECT jsonb_object_agg(key, pg_temp.safe_result(value))
                FROM jsonb_each(v) WHERE NOT pg_temp.private_detail(key || ':')), '{}');
        ELSE RETURN to_jsonb(pg_temp.safe_detail(v #>> '{}'));
    END CASE;
END
$$;

UPDATE inference_calls SET error = pg_temp.safe_detail(error), reply = pg_temp.safe_detail(reply)
WHERE pg_temp.private_detail(error) OR pg_temp.private_detail(reply);
UPDATE provider_observations SET account_error = pg_temp.safe_detail(account_error)
WHERE pg_temp.private_detail(account_error);
UPDATE work_items SET error = pg_temp.safe_detail(error), result = pg_temp.safe_result(result)
WHERE pg_temp.private_detail(error) OR pg_temp.private_detail(result::text);
UPDATE work_results SET body = CASE
    WHEN body ? 'to' AND pg_input_is_valid(body->>'line', 'jsonb')
    THEN jsonb_set(body, '{line}', to_jsonb(pg_temp.safe_line(body->>'line')))
    ELSE pg_temp.safe_result(body) END
WHERE pg_temp.private_detail(body::text);
UPDATE work_items SET scope = jsonb_set(scope, '{error}',
    to_jsonb(pg_temp.safe_detail(scope->>'error')))
WHERE kind = 'settle' AND pg_temp.private_detail(scope->>'error');
UPDATE runs SET error = pg_temp.safe_detail(error), intake = pg_temp.safe_result(intake)
WHERE pg_temp.private_detail(error) OR pg_temp.private_detail(intake::text);
UPDATE jobs SET error = pg_temp.safe_detail(error) WHERE pg_temp.private_detail(error);
UPDATE step_failures SET last_error = pg_temp.safe_detail(last_error)
WHERE pg_temp.private_detail(last_error);
UPDATE fulltext_passes SET last_error = pg_temp.safe_detail(last_error)
WHERE pg_temp.private_detail(last_error);
UPDATE digests SET error = pg_temp.safe_detail(error) WHERE pg_temp.private_detail(error);
UPDATE deep_attempts SET error = pg_temp.safe_detail(error), trace = pg_temp.safe_result(trace),
    reviews = pg_temp.safe_result(reviews), usage = pg_temp.safe_result(usage)
WHERE pg_temp.private_detail(error) OR pg_temp.private_detail(trace::text)
    OR pg_temp.private_detail(reviews::text) OR pg_temp.private_detail(usage::text);
UPDATE deep_cards SET error = pg_temp.safe_detail(error), stats = pg_temp.safe_result(stats)
WHERE pg_temp.private_detail(error) OR pg_temp.private_detail(stats::text);
-- Process notes can quote a failed fetch or review. Drop a private link altogether so the
-- optional URL stays valid. Leave the rest of the read untouched.
UPDATE deep_cards SET card = jsonb_set(card, '{process_notes}', (
    SELECT jsonb_agg(pg_temp.safe_result(
        CASE WHEN pg_temp.private_detail(note->>'url') THEN note - 'url' ELSE note END
    ) ORDER BY ordinality)
    FROM jsonb_array_elements(card->'process_notes') WITH ORDINALITY AS n(note, ordinality)
)) WHERE jsonb_typeof(card->'process_notes') = 'array'
    AND pg_temp.private_detail((card->'process_notes')::text);
UPDATE integration_cursors SET last_error = pg_temp.safe_detail(last_error),
    setup_error = pg_temp.safe_detail(setup_error)
WHERE pg_temp.private_detail(last_error) OR pg_temp.private_detail(setup_error);
UPDATE eval_results SET error = pg_temp.safe_detail(error), grade_error = pg_temp.safe_detail(grade_error)
WHERE pg_temp.private_detail(error) OR pg_temp.private_detail(grade_error);
