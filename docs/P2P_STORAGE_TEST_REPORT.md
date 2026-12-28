# VPS storage rehearsal — 2026-12-28

Tested commit: `d2d1371a22544c44840363921f785414182be599`.

Observed terminal results: backup checksums passed; Python compilation passed; archive import and repeated import financial validation passed; rollback succeeded; staging P2P table empty after rollback; owner_state row retained. Production read-only checks showed unchanged P2P row count and nine-column schema. Final marker: GITHUB P2P TEST COMPLETE.

This confirms the rollback rehearsal, not durable production migration. Owner mapping, ID allocation, fee/status policy, timestamp semantics and API compatibility remain open. No private archive or financial totals are included.
