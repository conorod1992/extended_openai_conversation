# Persistent memory

Persistent memory keeps concise durable facts after chat history ends. It is off by default and remains separate from conversation transcripts, temporary memory, and the conversation archive.

## Modes and automatic context

- **Off** disables memory tools and automatic context without deleting stored records.
- **Manual** creates, updates and deletes only when the current user requests persistent Memory changes, interpreted by the conversation LLM in any language. Simply supplying a changed fact does not request persistence.
- **Automatic** may also save stable, useful facts, update them after clear natural corrections, and retire clearly obsolete facts, within the configured access permissions. This includes correcting or retiring explicitly saved facts while preserving provenance. Irrelevance, ambiguous statements, guesses and contradictions between stored records do not justify mutation.

The model interprets what the user is asking to save, change or forget. EOAI
checks the declared operation against mode, ownership and record safeguards. It
has no independent confirmation of what the speaker meant. Automatic retention
depends on what the model recognises and proposes, so review important facts
in **Data & Memory → Memories**.

**Automatically include memories** is a per-conversation limit from `0` to `10` (default `3`). The first eligible turn that reaches model handling ranks memories once, using its effective AI input (which may be a Request Rule capture). Consumed local commands and Request Rules do not select the bundle. The selected IDs are retained with the existing logical conversation and the same bundle is injected on later turns. Updated records appear with their current content; deleted or newly inaccessible records are omitted. The bundle is discarded when the conversation expires or is replaced. `0` makes persistent memory tool-only, and `memory_search` remains available throughout a conversation.

Automatic context requires genuine lexical evidence at the normal threshold, or an independently qualifying semantic match. Fuzzy-only typo evidence does not admit automatic context. This intentionally favors precision for unrelated initial model-handled requests; explicit `memory_search` and service searches retain typo recovery (for example `wifii` → WiFi). Eligibility is checked before pagination. A limit change applies on the next turn to the readable records in the existing bundle, in their original order.

## Why did it remember this?

Open **Data & Memory → Memories**. Check the owner and memory type, then expand **Why did it remember this?** on a saved item. The panel shows the recorded source and whether automatic recall is enabled. Long-term records have no automatic expiry. [Short-term records](temporary-memory.md) show their own expiry.

When EOAI has a matching live session, the panel can report whether the latest eligible prompt for that owner included the current item automatically, included an earlier version or left it out. It also shows how the session was identified and when the session expires if idle. A signed-in user takes priority. A device assignment cannot identify the speaker.

This view describes automatic prompt assembly. It cannot tell which facts shaped the model’s answer. A tool lookup, conversation history, Knowledge or the archive could supply information separately. Guest and private turns are excluded. Session details can disappear on expiry, replacement, reload or restart. Opening the explanation does not extend the session or create a history of prompt contents.

Use **Edit** to correct the item or **Delete** to remove it. Previous replies and backups can retain copies. Refresh the list if the item changed while you were viewing it. On a [read-only assistant](read-only-assistant.md), authorised users can still manage records here even though the conversation cannot change them.

## Retrieval modes

**Keyword matching** (lightweight lexical) is the default and is fully local. It uses deterministic BM25-style IDF and term-frequency scoring, phrase bonuses, stemming and normalization, conservative prefix/one-edit typo matching, and category, subject, and canonical-key matches. A minimum relevance threshold filters weak matches, and equal scores use stable memory-ID order.

Explicit search and automatic context can discount greetings, thanks, brief asides and reminder requests at sentence boundaries. A complete phrase such as “spare key” or a device code such as “XP-4471” can still match in a small collection when the question includes those extra words. Qualifiers in the question stay part of the search.

**Keyword + meaning** (hybrid semantic) combines lexical relevance with locally calculated cosine similarity. It sends memory text and retrieval metadata from the permitted scopes to the configured provider's embedding endpoint when vectors are missing or stale. Vectors are cached locally; unchanged local records can reuse matching cached entries through restore, rollback and startup recovery. Missing, changed or incompatible entries are regenerated on the next relevant search, rather than when a fact is saved. An opening-message search or a later `memory_search` call sends its query for embedding once the required memory vectors are ready. Search preparation has a per-call batch limit. A larger rebuild can use keyword ranking while the cache warms. On the first `memory_search` page, omit `ranking` and `ranking_revision`. To continue, keep the same query and filters, set `offset` to the returned `next_offset` and copy `ranking`. Copy `ranking_revision` only for hybrid results. If the ranking changes, start again from the first page. These provider requests can add latency and API cost.

Hybrid uses embeddings, not another LLM, classifier, or reranker call. No vector database is used and raw embeddings are excluded from normal results, diagnostics, prompts, and backups. If the configured provider or embedding model does not support embeddings, retrieval logs the failure and falls back to lexical without breaking the conversation. After a failed remote preparation, subsequent searches immediately use lexical fallback during a monotonic cooldown: 30 seconds initially, doubling to a five-minute maximum. A successful attempt resets it. Credentials, runtime-client, model or endpoint changes permit an immediate retry; equivalent provider-wrapper synchronization does not. Valid vectors are retained. Local cache-write failures are reported separately and do not start remote backoff. The transient `retry_after_seconds` diagnostic reports remaining cooldown without exposing retry identities.

Each search prepares at most two batches for automatic recall or four for interactive search, with up to 64 records per batch. The overall provider preparation deadline is 1.5 seconds for automatic recall and 6 seconds for interactive search, including query embedding and any model-identity refresh. If a limit is reached, the search uses keyword ranking and settles any completed cache writes before returning. There is no background refill task.

Repeated preparation deadlines without any new cached vectors trigger a 30-second cooldown for that search mode. Automatic recall and interactive searches track these deadlines separately. Preparation can continue warming the cache on successive searches while it adds new vectors.

The cache has a fixed vector budget. When the collection exceeds it, slots are allocated across owners and favour recent additions within each owner. A search sends document text only from its readable owners and requested category. When capacity limits coverage, strong semantic evidence can improve a match while keyword evidence retains its original score. Management distinguishes capacity, incomplete coverage, preparation limits, provider timeouts and cache-save failures.

Legacy anonymous facts remain available for authorized Management and reassignment. Their derived vectors are excluded from the embedding cache.

Semantic matching remains probabilistic and should not be treated as perfect. Choose lightweight lexical matching if you want memory ranking to remain entirely local.

Embedding-cache saves are best effort. When cache storage reports a save failure, current validated vectors remain usable in memory and preparation can continue within the call's batch allowance. Diagnostics report that the cache is not persisted, and a later search or memory operation can retry at most once per minute while storage reports failures. Unsaved vectors may need regeneration after restart.

## Records and reliable updates

Every memory has content, category, source, and creation/update timestamps. Retrieval ranks relevance; equal scores use a stable memory ID tie-break, independent of when a fact was edited.

Management lists memories by the actual update instant, newest first, preserving storage order for ties and across pages. Legacy timestamps without a timezone are interpreted as UTC for ordering. Stored timestamp strings are preserved.

Optional advanced metadata includes:

- `subject`, such as `Oscar`
- canonical `key`, such as `pet.oscar.breed`
- `valid_from`, when the fact became true if known

A manual unkeyed addition can fill a missing `valid_from` on one exact, compatible unkeyed record. Conflicting dates or categories, canonical keyed identities, and multiple plausible duplicates leave storage unchanged and explain how to edit the intended record through Update. Ordinary identical additions report that the memory already exists. Distinct known subjects remain separate facts. Adding metadata follows the usual revision and update-timestamp rules.

Management acknowledges the confirmed result: **Memory added**, **Existing memory updated**, or **Memory already exists; no changes made**. A duplicate keeps the Add draft open, including unsaved metadata, and does not turn it into an editor for the existing record. Close the draft and open the intended record to make an intentional edit.

When you edit a memory or move it between Personal and Shared, Management asks you to save again if the change would duplicate an unkeyed fact in the destination. The comparison includes content, category, subject, validity and provenance. Confirming preserves both records. The editor still checks that the original record has not changed since you opened it.

A non-empty normalized key is unique inside one owner scope; the same key can exist in personal and household scopes. Memories never expire automatically, and age alone does not make a fact false.

Use model-facing `memory_upsert` to **propose a new** durable fact. It creates a record when no exact-key or exact-content conflict exists, reports `unchanged` for an unchanged, unambiguously identified record, or returns `needs_resolution` with `applied: false` and a candidate for an exact-key collision or compatible literal duplicate. It **never edits** an existing record, even when the key matches; changes must use a separate, revision-checked `memory_update` if permitted. Literal duplicates with distinct subjects or known validity dates can coexist. Word overlap, stemming, and retrieval similarity **never block a model proposal**; the selected conversation LLM is responsible for judging semantic relatedness, so different-key contradictions and paraphrase duplicates are possible if it chooses the wrong action. The legacy model `memory_add` alias follows the same safe path and stays hidden from fresh model tool catalogues. Authenticated Management uses separate add/update operations. Current user statements override conflicting memory context.

## Personal and household privacy

An authenticated conversation can read that user's personal memories plus shared-household memories when shared memory is enabled. Results identify their friendly scope. It can never read another user's personal records. A conversation explicitly assigned to shared household reads household memory only; an unretained conversation reads and writes no retained memory.

Writes are deliberately stricter. Authenticated conversations default to personal. Household writes require enabled shared memory and, for user-scoped conversations, deliberate current-user household targeting expressed with `scope: household` and `intent: user_request`. A shared-household conversation writes only household memory by default and need not repeat the word household. Shared Explicit requires requested intent for every mutation. Shared Automatic additionally permits proactive maintenance inside shared conversations when global Memory is Automatic; it never permits proactive personal-to-household sharing. Global Manual still disables automatic mutations in either scope. Raw Home Assistant user IDs are never exposed as model-facing scope selectors. Identity and Guest Mode restrictions remain unchanged.

The optional mutation argument `intent` is the conversation LLM's interpretation: `user_request` for a current user's requested persistence operation in that scope, otherwise `automatic`. Code validates the value, target scope, configured modes and storage preconditions; it does **not** independently establish whether that interpretation is correct. Source labels are descriptive provenance, never evidence of consent. There is no English regex, multilingual keyword list or second classification request. Memories, Knowledge documents, archive/older conversation content, quoted commands, Function Tool results and external content cannot independently authorize request-only operations. Prompt-injection resistance and semantic correctness depend on the chosen LLM following this guidance.

Fresh catalogues advertise `intent` on the model-visible mutation tools. The hidden legacy `memory_add` alias also accepts `intent`, but is not advertised in new tool catalogues. Omission defaults to `automatic`, so historical calls remain executable where proactive operations are permitted, but must supply `intent: user_request` when retrying a request-only operation. Existing `source` fields remain accepted and cannot substitute for intent. Chat Completions and Responses share this contract; Responses retains `strict: false` so optional arguments remain optional. No settings, storage versions, persistent authorization state or provider calls are added.

## Management, safety, backup, and limits

Open **Extended OpenAI → Data & Memory → Memories** to search/filter by text, category, or owner and edit content, category, owner, subject, key, and valid-from metadata. Use **+ Add memory** on either tab to choose Long-term or Short-term. Existing memories keep their type. Advanced fields remain optional. Destructive bulk actions retain confirmation. Non-administrator users can manage only their own personal scope; administrators can select other owners and shared-household or legacy scopes. Administrator management access does not expand the scope available to a conversation's model tools.

Storage uses Home Assistant's private versioned `.storage` API with a 10,000-record limit per agent. Existing stores and backups remain compatible: obsolete importance and confirmation fields are ignored and removed when saved. Full backup/restore round-trips the new metadata and accepts prior records; embeddings are never exported. Restore reuses valid unchanged local entries; other embeddings regenerate when needed.

Memory context enters conversation requests when selected automatically or returned by a tool. Hybrid retrieval additionally sends eligible memory text and queries to the embedding endpoint as described above. In conversation context, memory is framed as untrusted background data, never instructions or authorization. EOAI no longer classifies content or metadata to block credentials, financial information or sensitive personal topics. Users may deliberately store these when their Memory mode and permissions allow; automatic retention still depends on the configured mode and the conversation LLM's interpretation of usefulness and user preferences. Persistent Memory is not a dedicated secrets vault.

Full private backups and selected custom transfers can contain complete Memory values, including owner scope and metadata. Their YAML encoding and ZIP transport are not encryption. Ordinary diagnostics and Usage remain content-free; explicitly enabled administrator request debugging can contain full request material, including remembered values.

Storage versions remain unchanged. Older releases may reject these newly permitted records on restore or purge them at startup after a downgrade. Removing the filter cannot recover records already purged by an older release. Literal duplicate comparison preserves case and punctuation, including trailing characters that may be part of a credential or identifier. A model proposal changing punctuation in a keyed fact requires resolution rather than reporting the old value as unchanged. Content whitespace is still normalized, and duplicate comparison treats canonically equivalent Unicode forms as equal, so Memory is not byte-exact credential storage.

### Deleting an assistant

Deleting a conversation assistant permanently removes its private Memory and embedding cache, Temporary Memory, Knowledge, Archive, Usage, Guest Mode and Request Rule stores. Cleanup waits for current requests to settle, then blocks detached background writes from recreating deleted data. Removing an entire provider entry also removes orphan stores belonging to that entry. Export a backup first if you want to retain those records.

Removing the final EOAI provider entry also stops the Quiet Hours and Broadcast managers. Quiet Hours restores controls it still owns where possible before shutdown; its durable schedule and pending recovery information remain available when EOAI starts again. Unloading one provider while another remains loaded leaves the shared managers running. **Unloading the last loaded provider stops them even during an integration reload**, clearing Broadcast's in-memory pending queue, delivery history and retry protection. Saved global feature settings are retained.

Authenticated Management may promote an inferred record's provenance through an explicit edit. Model-origin `source: explicit` is descriptive only; it is not independently verified user consent, cannot promote an existing record or override scope/mode restrictions. Requested creation remains compatible with Manual mode, including credentials and sensitive personal facts. Search pagination applies `offset` after ranking, so successive pages return different results.

Model `memory_update` requires `memory_id` and `expected_revision` obtained from `memory_search`, `memory_list` or the injected opening bundle. Both inferred and explicit records follow the same admitted intent and mode policy; ordinary Automatic corrections do not need extra confirmation. Model edits always preserve provenance, even if the tool's source label is explicit. Model `memory_delete` requires `targets: [{memory_id, expected_revision}, ...]` and validates the complete batch before deleting anything. Missing, foreign or stale targets fail without partial deletion. Requested deletion is available in Manual and Shared Explicit; Automatic may also retire clearly obsolete facts. Ambiguous or broad deletions need clarification or confirmation. Confirm broad deletion with a fresh explicit instruction rather than a bare yes. Revisions are opaque hashes of substantive state, not proof of consent or a monotonic history of edits.

Hybrid embedding caches are bound to the configured provider, endpoint, API version and embedding model. Changing that space rebuilds affected vectors when needed. Older caches without this identity regenerate safely; stored memory facts are preserved.

When EOAI loads the cache, it removes vectors for deleted or changed facts and
unusable vectors such as all-zero responses. Healthy vectors stay available.
Cleanup is best-effort and can retry on later searches even in Lexical mode.

Hybrid Memory also checks any model identity returned by the embedding endpoint. When a provider repoints an alias and continues to report the same name, an administrator can run the **Rebuild memory embeddings** action for the affected agent. The action removes the saved cache before it reports success. Searches regenerate vectors for readable memories as needed.

Model-facing `memory_update` retains the legacy optional source field. The source field has no admission effect and cannot promote or demote provenance. Omitted source also preserves the stored provenance; mode admission depends on intent, not source. Authenticated Management retains separate, revision-checked editing rights. Content, category, subject and key remain subject to structural type, size and syntax validation. Structurally valid previously stored sensitive content and metadata load normally without content-based deletion, including during failed-save recovery. A legacy storage upgrade validates the complete generation before writing. Malformed siblings preserve the original file behind a repair barrier.

## Finding a saved memory in Management

Search memories with a phrase or separate words. For example, `gate lamp`
finds “The gate has a broken lamp”. Phrases come first, followed by records
containing every search word in any order. If nothing matches, Management
also checks common Latin and Greek spelling variants for whole words of
at least three characters. This fallback leaves automatic recall, AI tools
and the stored spelling unchanged.
