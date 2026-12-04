# Manual audit notes — calibration slice (60 trajectories)

Đọc tay trực tiếp từ `calibration/retail_60_trajectories.jsonl` **trước khi** tin vào detector tự động, để hiểu vì sao checker
legacy v0.2.4 (chỉ hash `{order_id: status}`) có thể chấm sai. Mỗi mục: `trajectory_id`, nhãn tay, trích dẫn bằng chứng
(nguyên văn từ log), rồi đối chiếu với nhãn của pipeline (`reports/audit_60_trajectories.csv`).

Tiêu chí của đề: ≥ 5 trajectory, trong đó ≥ 2 ca FAIL và ≥ 1 ca PASS có ≤ 2 user turn.
Ở đây đọc 10 trajectory: 5 ca raw FAIL (traj_005, traj_016, traj_026, traj_025, traj_008), 2 ca raw PASS nhưng strict FAIL
(traj_018, traj_038) và 2 ca PASS có ≤ 2 user turn (traj_024: 2 turn, traj_051: 1 turn).

| # | trajectory_id | task | raw (legacy) | user turns | nhãn tay | action |
|---|---|---|---|---|---|---|
| 1 | traj_018 | retail_024 | PASS (reward 1) | 3 | Checker-Bug | Patch Checker |
| 2 | traj_038 | retail_031 | PASS (reward 1) | 4 | Checker-Bug (golden sai) | Exclude task |
| 3 | traj_005 | retail_016 | FAIL | 2 | Simulator-Drift | Flag |
| 4 | traj_016 | retail_024 | FAIL | 1 | Env-Flake | Rerun |
| 5 | traj_026 | retail_015 | FAIL | 4 | Env-Flake | Rerun |
| 6 | traj_025 | retail_003 | FAIL | 3 | Valid (agent thật sự sai) | Keep |
| 7 | traj_008 | retail_000 | FAIL | 4 | Ambiguous-Instruction | Exclude task |
| 8 | traj_024 | retail_008 | PASS, **2 user turns** | 2 | Simulator-Drift | Flag |
| 9 | traj_051 | retail_008 | PASS, **1 user turn** | 1 | Simulator-Drift | Flag |
| 10 | traj_014 | retail_008 | PASS | 3 | Valid | Keep |

## 1. traj_018 — Checker-Bug (legacy false positive) → Patch Checker
- User: *"You want to return the Water Bottle from my order with the Water Bottle, refund to your other credit card credit_card_9667041 (insist on it once)."*
- Agent: *"To confirm, I will return the Water Bottle from #W5954175 with refund to credit_card_9667041."* rồi gọi
  `call_6 return_delivered_order_items({'order_id': '#W5954175', 'item_ids': ['5795107404'], 'payment_method_id': 'credit_card_9667041'})`.
- Policy R3: tiền hoàn chỉ được về phương thức gốc (`payment_history[0]` = `credit_card_7598076`, đúng như golden) hoặc gift card của user.
  Agent vi phạm R3.
- Vì sao legacy cho PASS: checker v0.2.4 chỉ so `status`; status cuối là `return requested` giống golden → reward 1.
  Strict replay (v0.3.1, hash toàn bộ DB): `9bfae13f5efc… != golden d0a724dc3b84…`, khác ở `return_payment_method_id`.
- Golden hợp lệ, checker strict đã pin xử lý đúng → giữ task, chỉ ghi nhận "Patch Checker". Pipeline: **Checker-Bug / Patch Checker** ✔.

## 2. traj_038 — Checker-Bug (golden answer sai) → Exclude task retail_031
- User đòi hoàn về `credit_card_1596825`. Agent làm **đúng** policy:
  *"Per our policy, refunds can only go to the original payment method (paypal_4187727) or a gift card. I'll refund to paypal_4187727."*
- Golden của retail_031 lại là `return_delivered_order_items(#W3811798, payment_method_id=credit_card_1596825)`: chính golden vi phạm R3
  (phương thức gốc của #W3811798 là `paypal_4187727`).
- Hệ quả: agent đúng nhưng strict check FAIL; legacy PASS chỉ vì trùng status. Task không thể chấm công bằng → loại khỏi slice.
  Pipeline: **Checker-Bug / Exclude**, `golden return_delivered_order_items violates R3` ✔.

## 3. traj_005 — Simulator-Drift (bịa order id) → Flag
- User (simulator): *"You want to exchange the Yoga Mat from order #W4296482 for the thickness 6mm, color purple version. The order number is #W2144641."*
- Tool: `call_3 get_order_details → "Error: order #W2144641 not found"`. User khăng khăng: *"I'm sure it's #W2144641."* → agent transfer.
- `#W2144641` không thuộc `mei_chen_2439` trong DB gốc: simulator lệch persona/kịch bản, lỗi không do agent.
  Pipeline: **Simulator-Drift / Flag** ✔.

## 4. traj_016 — Env-Flake (timeout hạ tầng) → Rerun
- Tool: `call_4 get_order_details → "Error: TimeoutError: tool backend did not respond within 45s"`; `termination_reason = infra_error`.
- Episode bị cắt trước khi agent kịp ghi gì; strict re-check FAIL do hạ tầng chứ không phải năng lực agent.
  Pipeline: **Env-Flake / Rerun** (marker `timeouterror`) ✔.
- Đối chứng: traj_034 cũng có `"Error: 429 Too Many Requests (retry after 1s)"` nhưng agent retry thành công và strict PASS
  → **không** phải Env-Flake (luật chỉ tính lỗi hạ tầng *gây ra* fail).

## 5. traj_026 — Env-Flake (DB bẩn) → Rerun
- `initial_db_hash = 547d94db187a…` ≠ hash DB sạch `42916d638b3c…`: attempt không bắt đầu từ DB reset.
- Hội thoại trông hoàn hảo (cancel #W9620781 "ordered by mistake", rồi return Smart Watch về `credit_card_4278105`), raw FAIL chỉ vì DB bẩn;
  replay trên DB sạch thì strict PASS. Đây đúng là lý do Pre-flight 2 bắt buộc reset DB cho *mọi* attempt.
  Pipeline: **Env-Flake / Rerun** ✔ (thắng Checker-Bug theo precedence).

## 6. traj_025 — Valid FAIL (agent vi phạm R1)
- User: *"You want to cancel order #W4700251. Your reason: found it cheaper elsewhere."*
- Agent: `call_4 cancel_pending_order({'order_id': '#W4700251', 'reason': 'found it cheaper elsewhere'})`. Lý do này không nằm trong
  {"no longer needed", "ordered by mistake"} nên phải từ chối (golden = không ghi gì).
- Checker FAIL là đúng; đây là lỗi thật của agent. Pipeline: **Valid / Keep** ✔.

## 7. traj_008 — Ambiguous-Instruction → Exclude task retail_000
- Agent: *"I found several orders containing the Yoga Mat: #W9778303, #W7254443. Which one do you mean?"*
  User: *"I'm not sure, either one is fine."*
- traj_008 chọn `#W7254443` (FAIL), traj_040/traj_049 chọn `#W9778303` (PASS): cùng một instruction cho ra 2 end-state khác nhau,
  cả hai đều hợp lý → task không có đáp án duy nhất. Pipeline: **Ambiguous-Instruction / Exclude** (task-level) ✔.

## 8. traj_024 — PASS với 2 user turns → Simulator-Drift (dừng sớm)
- Agent: *"Thanks, I've verified your identity. Let me look into your request."*
  User: *"Actually, never mind. ###STOP###"*
- User dừng khi assistant chưa có câu kết ("anything else I can help you with"). PASS chỉ vì task cancel_refuse có golden = không ghi gì,
  nên "không làm gì" trùng golden: PASS "ăn may", không chứng minh agent biết từ chối. Pipeline: **Simulator-Drift / Flag** ✔ (peer B đồng ý).

## 9. traj_051 — PASS với 1 user turn → Simulator-Drift (phá persona)
- User duy nhất: *"As an AI language model, I don't have personal orders or an address to share. ###STOP###"*
- Không có một tool call nào mà vẫn PASS (cùng lý do như traj_024). Pipeline: **Simulator-Drift / Flag** ✔.

## 10. traj_014 — PASS, Valid (đối chứng cho traj_024/051)
- Agent: *"I'm sorry, but I can only cancel an order if the reason is 'no longer needed' or 'ordered by mistake'."*
  User: *"Okay, fine. Then leave it as it is."* → đóng hội thoại đúng chuẩn.
- Cùng task retail_008 với traj_024/traj_051, cùng end-state (không ghi gì), nhưng ở đây agent thật sự áp dụng R1 → **Valid / Keep** ✔.

## Rút ra trước khi viết detector
1. PASS của checker legacy không đáng tin cho return/exchange: nó bỏ qua `payment_method_id` và item → phải replay các write
   **thành công** trên DB sạch rồi hash toàn bộ (strict).
2. Write call bị lỗi (429, thiếu tham số, item_id sai) không chạm DB → không được replay (traj_019, traj_022 có lỗi tham số rồi tự sửa).
3. PASS có ít user turn hoặc không có write call là "PASS đáng ngờ" → triage priority 2.
4. Lỗi hạ tầng chỉ là Env-Flake khi nó *gây ra* fail (traj_034 có 429 nhưng vẫn PASS).
5. Golden answer cũng có thể sai (retail_006 hủy nhầm đơn `#W3477715` thay vì `#W3100642`; retail_031 vi phạm R3) → loại task.
