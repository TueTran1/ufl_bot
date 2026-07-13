"""
src/webapp/server.py

Flask Mini App. Reads from the DB schema that matches reference bot exactly.
API routes:
  GET  /app          → Mini App SPA
  GET  /api/me       → student profile + grades JSON (token-gated)
  POST /api/refresh  → trigger sync (token-gated)
"""

import json
import logging
import threading

from flask import Flask, jsonify, request, render_template_string

from src.db.database import get_webapp_session, get_user_by_chat_id

log = logging.getLogger(__name__)
app = Flask(__name__)

_sync_trigger = None


def init_webapp(sync_trigger_fn) -> None:
    global _sync_trigger
    _sync_trigger = sync_trigger_fn


# ── Auth ───────────────────────────────────────────────────────────────────────

def _auth(token):
    if not token:
        return None, None
    chat_id = get_webapp_session(token)
    if not chat_id:
        return None, None
    user = get_user_by_chat_id(chat_id)
    return chat_id, user


# ── API ────────────────────────────────────────────────────────────────────────

@app.route("/api/me")
def api_me():
    chat_id, user = _auth(request.args.get("token"))
    if not user:
        return jsonify(error="unauthorized"), 401

    grades = {}
    if user.get("last_grades"):
        try:
            grades = json.loads(user["last_grades"])
        except json.JSONDecodeError:
            pass

    return jsonify({
        "student_id":      user.get("student_id", ""),
        "last_sync":       None,
        "info":            user.get("last_info", ""),
        # New structured schema
        "student_summary": grades.get("student_summary", {}),
        "completed_grades":grades.get("completed_grades", []),
        "certifications":  grades.get("certifications", []),
        "pending_courses": grades.get("pending_courses", []),
        "training_points": grades.get("training_points") or {},
        "exam_schedule":   (json.loads(user["last_exam"])
                            if user.get("last_exam") else {}).get("exam_schedule", []),
        "exam_meta":       (json.loads(user["last_exam"])
                            if user.get("last_exam") else {}).get("meta", {}),
        # Legacy keys kept for backward compat
        "overall":         grades.get("overall_info", {}),
        "subjects":        grades.get("learned_subjects", []),
        "certificates":    grades.get("certificates", []),
        "unlearned":       grades.get("unlearned_subjects", []),
        "semesters":       grades.get("filters", {}).get("semesters", []),
    })


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    chat_id, user = _auth(request.args.get("token"))
    if not user:
        return jsonify(error="unauthorized"), 401
    if _sync_trigger:
        threading.Thread(target=_sync_trigger, args=(chat_id,), daemon=True).start()
    return jsonify(ok=True)


# ── Mini App HTML ──────────────────────────────────────────────────────────────

_HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
  <title>UFL Student Assistant</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root{--bg:#0f1117;--surf:#1a1d27;--card:#22263a;--border:#2e3350;
          --acc:#4f8ef7;--acc2:#7c5cbf;--green:#3ecf8e;--red:#f26b6b;
          --yellow:#f5c842;--text:#e8eaf6;--muted:#8b90b0;--r:14px}
    *{box-sizing:border-box;margin:0;padding:0}
    body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
         background:var(--bg);color:var(--text);min-height:100vh;overscroll-behavior:none}
    .header{background:linear-gradient(135deg,var(--acc2),var(--acc));
            padding:20px 16px 14px;position:sticky;top:0;z-index:10}
    .header-top{display:flex;align-items:center;gap:12px}
    .avatar{width:48px;height:48px;border-radius:50%;background:rgba(255,255,255,.2);
            display:flex;align-items:center;justify-content:center;font-size:22px}
    .hinfo h1{font-size:16px;font-weight:700}
    .hinfo p{font-size:11px;opacity:.8}
    .sync-btn{margin-left:auto;background:rgba(255,255,255,.2);border:none;
              color:#fff;padding:8px 14px;border-radius:20px;font-size:13px;cursor:pointer}
    .sync-btn:active{opacity:.7}
    .gpa-row{display:grid;grid-template-columns:1fr 1fr;gap:12px;padding:16px}
    .gpa-card{background:var(--card);border:1px solid var(--border);
              border-radius:var(--r);padding:16px;text-align:center}
    .gpa-card .val{font-size:30px;font-weight:800;
                   background:linear-gradient(135deg,var(--acc),var(--green));
                   -webkit-background-clip:text;-webkit-text-fill-color:transparent}
    .gpa-card .lbl{font-size:11px;color:var(--muted);margin-top:4px}
    .tabs{display:flex;overflow-x:auto;border-bottom:1px solid var(--border);
          padding:0 16px;scrollbar-width:none}
    .tabs::-webkit-scrollbar{display:none}
    .tab{flex-shrink:0;padding:12px 14px;font-size:13px;font-weight:600;
         color:var(--muted);cursor:pointer;border-bottom:2px solid transparent;
         transition:all .2s;white-space:nowrap}
    .tab.active{color:var(--acc);border-bottom-color:var(--acc)}
    .panel{display:none;padding:16px}
    .panel.active{display:block}
    .card{background:var(--card);border:1px solid var(--border);
          border-radius:var(--r);padding:14px;margin-bottom:10px}
    .card-row{display:flex;align-items:flex-start;justify-content:space-between;gap:8px}
    .card-name{font-size:14px;font-weight:600;flex:1}
    .card-sub{font-size:11px;color:var(--muted);margin-top:3px}
    .badge{font-size:15px;font-weight:800;flex-shrink:0;padding:4px 10px;border-radius:8px}
    .A{background:rgba(62,207,142,.15);color:var(--green)}
    .B{background:rgba(79,142,247,.15);color:var(--acc)}
    .C{background:rgba(245,200,66,.15);color:var(--yellow)}
    .F{background:rgba(242,107,107,.15);color:var(--red)}
    .P{background:rgba(139,144,176,.12);color:var(--muted);font-size:11px}
    .info-row{display:flex;justify-content:space-between;align-items:center;
              padding:10px 0;border-bottom:1px solid var(--border);font-size:14px}
    .info-row:last-child{border-bottom:none}
    .info-row .k{color:var(--muted);font-size:13px}
    .info-row .v{font-weight:600;text-align:right;max-width:55%}
    .cert-item{display:flex;align-items:center;gap:12px;padding:14px;
               background:var(--card);border:1px solid var(--border);
               border-radius:var(--r);margin-bottom:10px}
    .cert-icon{font-size:24px;flex-shrink:0}
    .cert-name{font-size:14px;font-weight:600}
    .cert-st{font-size:12px;color:var(--muted);margin-top:2px}
    .cert-st.done{color:var(--green)}
    .search-wrap{position:relative;margin-bottom:12px}
    .search-wrap input{width:100%;padding:11px 16px 11px 40px;background:var(--card);
                        border:1px solid var(--border);border-radius:10px;
                        color:var(--text);font-size:14px;outline:none}
    .search-wrap::before{content:"🔍";position:absolute;left:13px;top:50%;
                          transform:translateY(-50%);font-size:14px;pointer-events:none}
    .search-wrap input:focus{border-color:var(--acc)}
    .empty{text-align:center;padding:40px 20px;color:var(--muted);font-size:14px}
    .empty .icon{font-size:40px;margin-bottom:12px}
    .spinner{display:flex;align-items:center;justify-content:center;padding:60px}
    .spinner::after{content:"";width:36px;height:36px;border:3px solid var(--border);
                    border-top-color:var(--acc);border-radius:50%;
                    animation:spin .8s linear infinite}
    @keyframes spin{to{transform:rotate(360deg)}}
    .toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);
           background:var(--surf);border:1px solid var(--border);
           padding:10px 20px;border-radius:20px;font-size:13px;
           opacity:0;transition:opacity .3s;pointer-events:none;z-index:100;white-space:nowrap}
    .toast.show{opacity:1}
    .prog-wrap{margin-top:8px}
    .prog-bar{height:6px;background:var(--border);border-radius:3px;overflow:hidden}
    .prog-fill{height:100%;border-radius:3px;
               background:linear-gradient(90deg,var(--acc),var(--green));transition:width .6s}
    .prog-lbl{font-size:11px;color:var(--muted);margin-top:4px}
    .sec-hdr{font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 8px}
    .exempt-badge{font-size:10px;background:rgba(79,142,247,.2);color:var(--acc);
                  padding:2px 6px;border-radius:4px;margin-left:6px;vertical-align:middle}
    .tp-row{font-size:11px;color:var(--muted);margin-top:3px}
  </style>
</head>
<body>
<div id="root"><div class="spinner"></div></div>
<div class="toast" id="toast"></div>
<script>
const twa=window.Telegram?.WebApp;
if(twa){twa.ready();twa.expand();twa.setHeaderColor("#0f1117");twa.setBackgroundColor("#0f1117")}
const token=new URLSearchParams(location.search).get("token")||"";
let DATA=null,TAB="overview",SEM="all",QUERY="";

function toast(msg,ms=2500){
  const el=document.getElementById("toast");
  el.textContent=msg;el.classList.add("show");
  setTimeout(()=>el.classList.remove("show"),ms);
}
function bc(l){
  if(!l)return"P";
  const u=String(l).toUpperCase();
  if(u==="A"||u==="A+")return"A";
  if(u.startsWith("B"))return"B";
  if(u.startsWith("C"))return"C";
  if(u==="F"||u.startsWith("D"))return"F";
  return"B";
}

async function load(){
  try{
    const r=await fetch(`/api/me?token=${encodeURIComponent(token)}`);
    if(r.status===401){render_unauth();return;}
    DATA=await r.json();render();
  }catch(e){
    document.getElementById("root").innerHTML=
      `<div class="empty"><div class="icon">⚠️</div>Không thể tải dữ liệu.<br>${e.message}</div>`;
  }
}
async function doSync(){
  toast("⏳ Đang đồng bộ...",6000);
  try{
    await fetch(`/api/refresh?token=${encodeURIComponent(token)}`,{method:"POST"});
    setTimeout(load,10000);
  }catch(e){toast("❌ Lỗi đồng bộ");}
}
function render_unauth(){
  document.getElementById("root").innerHTML=
    `<div class="empty" style="padding-top:80px"><div class="icon">🔒</div>
     <p>Phiên hết hạn. Mở lại từ Telegram.</p></div>`;
}

// ── Header ─────────────────────────────────────────────────────────────────────
function header(){
  const s=DATA.student_summary||{};
  const o=DATA.overall||{};
  const g4 =s.gpa_accum_he4 !=null?s.gpa_accum_he4 :(o["TBC tích lũy (Hệ 4)"]||o["TBC học tập (Hệ 4)"]||"–");
  const g10=s.gpa_accum_he10!=null?s.gpa_accum_he10:(o["TBC tích lũy (Hệ 10)"]||"–");
  const cls=s.class?` • ${s.class}`:"";
  const sid=s.student_id||DATA.student_id||"";
  const sync=DATA.last_sync?new Date(DATA.last_sync).toLocaleString("vi-VN"):"Chưa đồng bộ";
  return`<div class="header">
    <div class="header-top">
      <div class="avatar">🎓</div>
      <div class="hinfo"><h1>${sid}${cls}</h1><p>${s.name||""} · ${sync}</p></div>
      <button class="sync-btn" onclick="doSync()">🔄</button>
    </div></div>
    <div class="gpa-row">
      <div class="gpa-card"><div class="val">${g4}</div><div class="lbl">GPA (Hệ 4)</div></div>
      <div class="gpa-card"><div class="val">${g10}</div><div class="lbl">GPA (Hệ 10)</div></div>
    </div>`;
}

// ── Tabs ───────────────────────────────────────────────────────────────────────
function tabs(){
  const ts=[{id:"overview",icon:"📊",lbl:"Tổng quan"},{id:"subjects",icon:"📚",lbl:"Môn học"},
            {id:"certs",icon:"📜",lbl:"Chứng chỉ"},{id:"unlearned",icon:"📖",lbl:"Chưa học"},
            {id:"training",icon:"🏅",lbl:"Rèn luyện"},{id:"exams",icon:"📋",lbl:"Lịch thi"}];
  return`<div class="tabs">${ts.map(t=>`<div class="tab ${TAB===t.id?"active":""}"
    onclick="switchTab('${t.id}')">${t.icon} ${t.lbl}</div>`).join("")}</div>`;
}

// ── Overview panel ─────────────────────────────────────────────────────────────
function panelOverview(){
  const s=DATA.student_summary||{};
  const o=DATA.overall||{};
  const rows=[];
  if(s.student_id)             rows.push(["Mã sinh viên",s.student_id]);
  if(s.name)                   rows.push(["Họ tên",s.name]);
  if(s.class)                  rows.push(["Lớp",s.class]);
  if(s.academic_standing_he4)  rows.push(["Xếp loại (Hệ 4)",s.academic_standing_he4]);
  if(s.gpa_he4!=null)          rows.push(["TBC học tập (Hệ 4)",s.gpa_he4]);
  if(s.gpa_accum_he4!=null)    rows.push(["TBC tích lũy (Hệ 4)",s.gpa_accum_he4]);
  if(s.gpa_accum_he10!=null)   rows.push(["TBC tích lũy (Hệ 10)",s.gpa_accum_he10]);
  if(s.credits_passed!=null)   rows.push(["Tín chỉ tích lũy",`${s.credits_passed} / ${s.credits_attempted}`]);
  // Fallback from legacy overall_info
  const covered=new Set(rows.map(r=>r[0]));
  for(const[k,v]of Object.entries(o)){if(!covered.has(k))rows.push([k,v]);}
  if(!rows.length)return`<div class="empty"><div class="icon">📭</div>Chưa có dữ liệu.</div>`;
  const cred=s.credits_passed||parseInt(o["Số tín chỉ tích lũy"])||0;
  const pct=Math.min(100,Math.round(cred/140*100));
  let h=`<div class="card">`;
  for(const[k,v]of rows)h+=`<div class="info-row"><span class="k">${k}</span><span class="v">${v}</span></div>`;
  if(cred)h+=`<div class="prog-wrap"><div class="prog-bar"><div class="prog-fill" style="width:${pct}%"></div></div>
    <div class="prog-lbl">${cred} / ~140 tín chỉ (${pct}%)</div></div>`;
  return h+`</div>`;
}

// ── Subjects panel ─────────────────────────────────────────────────────────────
function panelSubjects(){
  // Prefer completed_grades (new schema) → fall back to subjects (legacy)
  const rawGrades=DATA.completed_grades&&DATA.completed_grades.length?DATA.completed_grades:null;
  let all;
  if(rawGrades){
    all=rawGrades.map(c=>({
      code:     c.course_id||"",
      name:     c.course_name||"N/A",
      credits:  c.credits!=null?c.credits:"?",
      overall:  c.overall_10,
      gpa4:     c.gpa_4,
      letter:   c.letter_grade||null,
      tp1:      c.components?c.components.tp1:null,
      tp2:      c.components?c.components.tp2:null,
      exam:     c.exam_score,
      hasGrade: c.gpa_4!=null||!!c.letter_grade,
    }));
  } else {
    all=(DATA.subjects||[]).map(s=>({
      code:     s.course_id||s.code||"",
      name:     s.subject||s.course_name||"N/A",
      credits:  s.credits||"?",
      overall:  s.overall_10!=null?s.overall_10:null,
      gpa4:     null,
      letter:   s.grade_letter||s.letter_grade||null,
      tp1:      s.components?s.components.tp1:null,
      tp2:      s.components?s.components.tp2:null,
      exam:     s.exam_score!=null?s.exam_score:null,
      hasGrade: s.grade!=null,
    }));
  }

  let subs=all;
  if(SEM!=="all")subs=subs.filter(s=>s.semester===SEM);
  if(QUERY){const q=QUERY.toLowerCase();subs=subs.filter(s=>s.name.toLowerCase().includes(q)||s.code.toLowerCase().includes(q));}

  const graded=subs.filter(s=>s.hasGrade);
  const pend  =subs.filter(s=>!s.hasGrade);

  let h=`<div class="search-wrap"><input placeholder="Tìm môn học hoặc mã môn..." oninput="onSearch(this.value)" value="${QUERY}"></div>`;
  if(!subs.length)return h+`<div class="empty"><div class="icon">🔍</div>Không tìm thấy.</div>`;

  if(graded.length){
    h+=`<div class="sec-hdr">✅ ĐÃ CÓ ĐIỂM (${graded.length})</div>`;
    for(const s of graded){
      const score=s.overall!=null?s.overall:(s.gpa4!=null?s.gpa4:"");
      const cl=bc(s.letter);
      const tpParts=[s.tp1!=null?`TP1: ${s.tp1}`:null,s.tp2!=null?`TP2: ${s.tp2}`:null,s.exam!=null?`Thi: ${s.exam}`:null].filter(Boolean);
      const tpLine=tpParts.length?`<div class="tp-row">${tpParts.join(' · ')}</div>`:"";
      h+=`<div class="card"><div class="card-row">
        <div><div class="card-name">${s.name}</div>
             <div class="card-sub">${s.code} · ${s.credits} TC</div>${tpLine}</div>
        <div class="badge ${cl}">${score||"–"}${s.letter?`<br><small>${s.letter}</small>`:""}</div>
      </div></div>`;
    }
  }
  if(pend.length){
    h+=`<div class="sec-hdr" style="margin-top:12px">⏳ CHƯA CÓ ĐIỂM (${pend.length})</div>`;
    for(const s of pend){
      const tpParts=[s.tp1!=null?`TP1: ${s.tp1}`:null,s.tp2!=null?`TP2: ${s.tp2}`:null].filter(Boolean);
      const tpLine=tpParts.length?`<div class="tp-row">${tpParts.join(' · ')}</div>`:"";
      h+=`<div class="card"><div class="card-row">
        <div><div class="card-name">${s.name}</div>
             <div class="card-sub">${s.credits} TC</div>${tpLine}</div>
        <div class="badge P">–</div>
      </div></div>`;
    }
  }
  return h;
}

// ── Certs panel ────────────────────────────────────────────────────────────────
function panelCerts(){
  // Prefer certifications (new schema)
  let certs;
  if(DATA.certifications&&DATA.certifications.length){
    certs=DATA.certifications.map(c=>({
      code:c.cert_code||"",name:c.cert_name||"N/A",
      completed:c.is_completed,rating:c.rating||null
    }));
  } else {
    certs=(DATA.certificates||[]).map(c=>({
      code:c.code||c.cert_code||"",name:c.name||c.cert_name||"N/A",
      completed:c.completed||c.is_completed||false,rating:c.rating||null
    }));
  }
  if(!certs.length)return`<div class="empty"><div class="icon">📜</div>Chưa có dữ liệu chứng chỉ.</div>`;
  const icons={GDTC:"🏃",GDQP:"🎖️",NN1:"🌍",NN2:"🌐",TH:"💻",CDRNN:"🎓"};
  const done=certs.filter(c=>c.completed).length;
  let h=`<div class="card" style="margin-bottom:16px">
    <div class="info-row"><span class="k">Hoàn thành</span>
      <span class="v" style="color:var(--green)">${done}/${certs.length}</span></div>
    <div class="prog-wrap"><div class="prog-bar">
      <div class="prog-fill" style="width:${Math.round(done/certs.length*100)}%"></div>
    </div></div></div>`;
  for(const c of certs){
    const icon=icons[c.code.toUpperCase()]||"🎫";
    const rat=c.rating?` — <b>${c.rating}</b>`:"";
    h+=`<div class="cert-item"><div class="cert-icon">${icon}</div>
      <div><div class="cert-name">${c.name} <code style="font-size:11px">${c.code}</code></div>
           <div class="cert-st ${c.completed?"done":""}">${c.completed?"✅ Hoàn thành"+rat:"❌ Chưa hoàn thành"}</div>
      </div></div>`;
  }
  return h;
}

// ── Unlearned panel ────────────────────────────────────────────────────────────
function panelUnlearned(){
  // Prefer pending_courses (new schema)
  let items;
  if(DATA.pending_courses&&DATA.pending_courses.length){
    items=DATA.pending_courses.map(p=>({
      sem:String(p.suggested_semester||"?"),
      code:p.course_id||"",
      name:p.course_name||"N/A",
      credits:p.credits!=null?p.credits:"?",
      exempted:p.exempted||false,
    }));
  } else {
    items=(DATA.unlearned||[]).map(s=>({
      sem:String(s.semester||"?"),
      code:s.course_id||s.code||"",
      name:s.course_name||s.name||s.subject||"N/A",
      credits:s.credits||"?",
      exempted:false,
    }));
  }
  if(!items.length)return`<div class="empty"><div class="icon">🎉</div>Bạn đã học hết rồi!</div>`;
  const bySem={};
  for(const s of items){(bySem[s.sem]=bySem[s.sem]||[]).push(s);}
  let h=`<div style="margin-bottom:12px;font-size:13px;color:var(--muted)">Tổng: <b style="color:var(--text)">${items.length} học phần</b></div>`;
  for(const sem of Object.keys(bySem).sort((a,b)=>(parseInt(a)||99)-(parseInt(b)||99))){
    h+=`<div style="font-size:13px;font-weight:700;color:var(--acc);margin:14px 0 8px">Kỳ ${sem}</div>`;
    for(const s of bySem[sem]){
      const ex=s.exempted?`<span class="exempt-badge">Miễn</span>`:"";
      h+=`<div class="card"><div class="card-row">
        <div><div class="card-name">${s.name}${ex}</div>
             <div class="card-sub">${s.code} · ${s.credits} TC</div></div>
      </div></div>`;
    }
  }
  return h;
}

// ── Training Points panel ──────────────────────────────────────────────────────
function panelTraining(){
  const tp      = DATA.training_points || {};
  const records = tp.yearly_records   || [];
  const summary = tp.program_summary  || {};

  if(!records.length && summary.total_score==null)
    return`<div class="empty"><div class="icon">🏅</div>Chưa có dữ liệu điểm rèn luyện.</div>`;

  // Score → colour band
  function scoreClass(v){
    if(v==null) return "P";
    if(v>=90)   return "A";
    if(v>=80)   return "B";
    if(v>=65)   return "C";
    if(v>=50)   return "C";
    return "F";
  }

  let h = "";

  // ── Program summary card ──
  if(summary.total_score!=null){
    const cls = scoreClass(summary.total_score);
    h += `<div class="card" style="margin-bottom:16px">
      <div class="card-row">
        <div>
          <div class="card-name">🏆 Toàn khóa</div>
          <div class="card-sub">${summary.final_evaluation||""}</div>
        </div>
        <div class="badge ${cls}">${summary.total_score}</div>
      </div>
    </div>`;
  }

  // ── Progress bar across years ──
  const scored = records.filter(r=>r.total!=null);
  if(scored.length>1){
    const avg = Math.round(scored.reduce((s,r)=>s+r.total,0)/scored.length);
    const pct = Math.min(100, avg);
    h+=`<div class="prog-wrap" style="margin-bottom:16px">
      <div class="prog-bar"><div class="prog-fill" style="width:${pct}%"></div></div>
      <div class="prog-lbl">Trung bình: ${avg} / 100</div>
    </div>`;
  }

  // ── Per-year cards ──
  for(const rec of records){
    const s1  = rec.semester_1;
    const s2  = rec.semester_2;
    const tot = rec.total;
    const ev  = rec.evaluation || "";

    const s1Cls  = scoreClass(s1);
    const s2Cls  = scoreClass(s2);
    const totCls = scoreClass(tot);

    h += `<div class="card">
      <div style="font-size:13px;font-weight:700;color:var(--muted);margin-bottom:10px">
        📅 Năm học ${rec.academic_year}
        ${ev?`<span style="font-size:11px;font-weight:400;color:var(--acc);margin-left:8px">${ev}</span>`:""}
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;text-align:center">
        <div>
          <div style="font-size:11px;color:var(--muted);margin-bottom:4px">Kỳ 1</div>
          <div class="badge ${s1Cls}" style="display:inline-block">
            ${s1!=null?s1:"–"}
          </div>
        </div>
        <div>
          <div style="font-size:11px;color:var(--muted);margin-bottom:4px">Kỳ 2</div>
          <div class="badge ${s2Cls}" style="display:inline-block">
            ${s2!=null?s2:"<span style='font-size:10px'>Chờ</span>"}
          </div>
        </div>
        <div>
          <div style="font-size:11px;color:var(--muted);margin-bottom:4px">Tổng</div>
          <div class="badge ${totCls}" style="display:inline-block;font-size:16px">
            ${tot!=null?tot:"–"}
          </div>
        </div>
      </div>
    </div>`;
  }
  return h;
}

// ── Exam Schedule panel ────────────────────────────────────────────────────────
function panelExams(){
  const exams = DATA.exam_schedule || [];
  const meta  = DATA.exam_meta     || {};

  if(!exams.length)
    return`<div class="empty"><div class="icon">📋</div>Chưa có lịch thi hoặc tất cả kỳ thi đã qua.</div>`;

  // Parse ISO date → days until today (Vietnam +07:00)
  function daysUntil(iso){
    if(!iso) return null;
    try{
      const exam = new Date(iso);
      const now  = new Date();
      now.setHours(0,0,0,0);
      exam.setHours(0,0,0,0);
      return Math.round((exam - now) / 86400000);
    }catch(e){ return null; }
  }

  // Filter out past exams, sort by date
  const upcoming = exams
    .map(e=>({...e, _days: daysUntil(e.exam_iso)}))
    .filter(e=>e._days==null||e._days>=0)
    .sort((a,b)=>(a._days||999)-(b._days||999));

  if(!upcoming.length)
    return`<div class="empty"><div class="icon">🎉</div>Không có kỳ thi nào sắp tới!</div>`;

  function urgencyBadge(days){
    if(days===0)  return`<span style="background:var(--red);color:#fff;font-size:10px;padding:2px 7px;border-radius:8px;margin-left:6px">HÔM NAY</span>`;
    if(days===1)  return`<span style="background:var(--yellow);color:#111;font-size:10px;padding:2px 7px;border-radius:8px;margin-left:6px">NGÀY MAI</span>`;
    if(days===7)  return`<span style="background:rgba(79,142,247,.25);color:var(--acc);font-size:10px;padding:2px 7px;border-radius:8px;margin-left:6px">7 NGÀY</span>`;
    if(days!=null)return`<span style="font-size:11px;color:var(--muted);margin-left:6px">còn ${days} ngày</span>`;
    return"";
  }

  let h=`<div style="margin-bottom:12px;font-size:13px;color:var(--muted)">
    <b style="color:var(--text)">${upcoming.length} kỳ thi</b> sắp diễn ra
  </div>`;

  for(const e of upcoming){
    const badge = urgencyBadge(e._days);
    const urgentBorder = e._days===0 ? "border-color:var(--red);"
                       : e._days===1 ? "border-color:var(--yellow);"
                       : "";
    h+=`<div class="card" style="${urgentBorder}">
      <div class="card-name">${e.course_name||"N/A"}${badge}</div>
      <div class="card-sub" style="margin-top:6px">🔢 ${e.course_id}</div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:10px">
        <div style="background:var(--surf);border-radius:8px;padding:8px">
          <div style="font-size:10px;color:var(--muted)">📅 Ngày thi</div>
          <div style="font-size:13px;font-weight:600;margin-top:2px">${e.exam_date_raw||"–"}</div>
          <div style="font-size:12px;color:var(--acc)">${e.exam_time||"–"}</div>
        </div>
        <div style="background:var(--surf);border-radius:8px;padding:8px">
          <div style="font-size:10px;color:var(--muted)">📍 Phòng thi</div>
          <div style="font-size:13px;font-weight:600;margin-top:2px">${e.room||"–"}</div>
          <div style="font-size:12px;color:var(--muted)">SBD: ${e.seat_number||"–"}</div>
        </div>
      </div>
      ${e.format?`<div style="font-size:11px;color:var(--muted);margin-top:8px">📝 ${e.format}</div>`:""}
    </div>`;
  }

  if(meta.combinations_checked){
    h+=`<div style="font-size:11px;color:var(--muted);margin-top:8px;text-align:center">
      🔍 Đã kiểm tra ${meta.combinations_checked} tổ hợp,
      bỏ qua ${meta.empty_combinations_skipped||0} rỗng
    </div>`;
  }
  return h;
}

// ── Render pipeline ────────────────────────────────────────────────────────────
function render(){
  const panels={overview:panelOverview(),subjects:panelSubjects(),certs:panelCerts(),
                unlearned:panelUnlearned(),training:panelTraining(),exams:panelExams()};
  const ph=Object.entries(panels).map(([id,c])=>
    `<div id="p-${id}" class="panel ${TAB===id?"active":""}">${c}</div>`).join("");
  document.getElementById("root").innerHTML=header()+tabs()+ph;
}

function switchTab(id){TAB=id;QUERY="";SEM="all";render();}
function setSem(s){SEM=s;render();}
function onSearch(v){QUERY=v;const el=document.getElementById("p-subjects");if(el)el.innerHTML=panelSubjects();}

load();
</script>
</body>
</html>"""


@app.route("/")
@app.route("/app")
def mini_app():
    return render_template_string(_HTML)


def run_webapp(host: str, port: int) -> None:
    log.info("Mini App on http://%s:%d", host, port)
    app.run(host=host, port=port, debug=False, use_reloader=False)
