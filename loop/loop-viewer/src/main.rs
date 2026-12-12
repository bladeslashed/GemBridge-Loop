#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use eframe::egui;
use rusqlite::{Connection, OpenFlags};
use std::path::PathBuf;
use std::time::{Duration, Instant};

#[derive(Clone, Copy, PartialEq, Eq)]
enum DetailTab {
    Overview,
    History,
    SqlQuery,
}

#[derive(Clone, Debug, Default)]
struct CriterionItem {
    text: String,
    done: bool,
}

#[derive(Clone, Debug, Default)]
struct LoopRecord {
    id: String,
    mode: String,
    title: String,
    goal: String,
    instructions: String,
    status: String,
    iteration: i64,
    max_iterations: i64,
    cwd: String,
    verify_cmd: String,
    criteria: Vec<CriterionItem>,
    last_summary: String,
    next_step: String,
    scratchpad: String,
    stop_reason: String,
    locked_until: String,
    sleep_until: String,
    created_at: String,
    updated_at: String,
}

#[derive(Clone, Debug, Default)]
struct HistoryRow {
    iteration: i64,
    summary: String,
    next_step: String,
    verify_exit_code: Option<i64>,
    verify_output: String,
    created_at: String,
}

struct LoopViewerApp {
    db_path: String,
    loops: Vec<LoopRecord>,
    selected_id: Option<String>,
    history: Vec<HistoryRow>,
    detail_tab: DetailTab,
    search_query: String,
    status_filter: String,
    status_msg: String,
    auto_refresh: bool,
    last_refresh: Instant,

    // SQL query tab state
    sql_input: String,
    sql_columns: Vec<String>,
    sql_rows: Vec<Vec<String>>,
    sql_error: String,
}

impl Default for LoopViewerApp {
    fn default() -> Self {
        let default_db = find_default_db_path();
        let mut app = Self {
            db_path: default_db.to_string_lossy().to_string(),
            loops: Vec::new(),
            selected_id: None,
            history: Vec::new(),
            detail_tab: DetailTab::Overview,
            search_query: String::new(),
            status_filter: "ALL".to_string(),
            status_msg: String::new(),
            auto_refresh: false,
            last_refresh: Instant::now(),
            sql_input: "SELECT id, title, status, iteration, max_iterations, sleep_until, updated_at\nFROM loops\nORDER BY datetime(updated_at) DESC\nLIMIT 25;".to_string(),
            sql_columns: Vec::new(),
            sql_rows: Vec::new(),
            sql_error: String::new(),
        };
        app.refresh();
        app
    }
}

fn find_default_db_path() -> PathBuf {
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            for candidate in [
                dir.join("loops.db"),
                dir.join("..").join("loops.db"),
                dir.join("..").join("..").join("loops.db"),
                dir.join("..").join("..").join("..").join("loops.db"),
            ] {
                if candidate.exists() {
                    return candidate.canonicalize().unwrap_or(candidate);
                }
            }
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        let local = cwd.join("loops.db");
        if local.exists() {
            return local;
        }
    }
    PathBuf::from("loops.db")
}

fn local_tz_offset(conn: &Connection) -> String {
    let diff: i64 = conn
        .query_row(
            "SELECT CAST(strftime('%s', 'now', 'localtime') AS INTEGER) - CAST(strftime('%s', 'now') AS INTEGER)",
            [],
            |row| row.get(0),
        )
        .unwrap_or(0);
    let sign = if diff >= 0 { '+' } else { '-' };
    let abs = diff.unsigned_abs();
    let hours = abs / 3600;
    let mins = (abs % 3600) / 60;
    format!("{sign}{hours:02}:{mins:02}")
}

fn local_now_iso(conn: &Connection) -> String {
    let offset = local_tz_offset(conn);
    let base: String = conn
        .query_row(
            "SELECT strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')",
            [],
            |row| row.get(0),
        )
        .unwrap_or_default();
    if base.is_empty() {
        base
    } else {
        format!("{base}{offset}")
    }
}

fn format_local_display(val: String, tz_offset: &str) -> String {
    let trimmed = val.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    format!("{trimmed} ({tz_offset})")
}

fn parse_criteria(raw: &str) -> Vec<CriterionItem> {
    let Ok(val) = serde_json::from_str::<serde_json::Value>(raw) else {
        return Vec::new();
    };
    let Some(arr) = val.as_array() else {
        return Vec::new();
    };
    arr.iter()
        .filter_map(|item| {
            if let Some(obj) = item.as_object() {
                let text = obj
                    .get("text")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                let done = obj.get("done").and_then(|v| v.as_bool()).unwrap_or(false);
                Some(CriterionItem { text, done })
            } else {
                item.as_str().map(|s| CriterionItem {
                    text: s.to_string(),
                    done: false,
                })
            }
        })
        .collect()
}

fn load_sqlite_loops(db_path: &str) -> Result<Vec<LoopRecord>, String> {
    let conn = Connection::open_with_flags(
        db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .map_err(|e| format!("Failed to open SQLite DB: {e}"))?;
    let _ = conn.busy_timeout(Duration::from_secs(5));
    let tz_offset = local_tz_offset(&conn);

    let mut stmt = conn
        .prepare(
            "SELECT id, mode, title, goal, instructions, criteria_json, verify_cmd, cwd,
                    status, iteration, max_iterations, last_summary, next_step, scratchpad,
                    stop_reason,
                    CASE WHEN COALESCE(locked_until, '') = '' THEN '' ELSE COALESCE(strftime('%Y-%m-%d %H:%M:%S', locked_until, 'localtime'), locked_until) END,
                    CASE WHEN COALESCE(sleep_until, '') = '' THEN '' ELSE COALESCE(strftime('%Y-%m-%d %H:%M:%S', sleep_until, 'localtime'), sleep_until) END,
                    CASE WHEN COALESCE(created_at, '') = '' THEN '' ELSE COALESCE(strftime('%Y-%m-%d %H:%M:%S', created_at, 'localtime'), created_at) END,
                    CASE WHEN COALESCE(updated_at, '') = '' THEN '' ELSE COALESCE(strftime('%Y-%m-%d %H:%M:%S', updated_at, 'localtime'), updated_at) END
             FROM loops
             ORDER BY datetime(updated_at) DESC
             LIMIT 100",
        )
        .map_err(|e| format!("Query failed: {e}"))?;

    let rows = stmt
        .query_map([], |row| {
            let criteria_raw: String = row.get(5)?;
            Ok(LoopRecord {
                id: row.get(0)?,
                mode: row.get(1)?,
                title: row.get(2)?,
                goal: row.get(3)?,
                instructions: row.get(4)?,
                criteria: parse_criteria(&criteria_raw),
                verify_cmd: row.get(6)?,
                cwd: row.get(7)?,
                status: row.get(8)?,
                iteration: row.get(9)?,
                max_iterations: row.get(10)?,
                last_summary: row.get(11)?,
                next_step: row.get(12)?,
                scratchpad: row.get(13)?,
                stop_reason: row.get(14)?,
                locked_until: format_local_display(row.get(15)?, &tz_offset),
                sleep_until: format_local_display(row.get(16)?, &tz_offset),
                created_at: format_local_display(row.get(17)?, &tz_offset),
                updated_at: format_local_display(row.get(18)?, &tz_offset),
            })
        })
        .map_err(|e| format!("Row read failed: {e}"))?;

    let mut out = Vec::new();
    for r in rows {
        out.push(r.map_err(|e| format!("Row decode failed: {e}"))?);
    }
    Ok(out)
}

fn load_sqlite_history(db_path: &str, loop_id: &str) -> Result<Vec<HistoryRow>, String> {
    let conn = Connection::open_with_flags(
        db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .map_err(|e| format!("Failed to open SQLite DB: {e}"))?;
    let _ = conn.busy_timeout(Duration::from_secs(5));
    let tz_offset = local_tz_offset(&conn);

    let mut stmt = conn
        .prepare(
            "SELECT iteration, summary, next_step, verify_exit_code, verify_output,
                    CASE WHEN COALESCE(created_at, '') = '' THEN '' ELSE COALESCE(strftime('%Y-%m-%d %H:%M:%S', created_at, 'localtime'), created_at) END
             FROM loop_history
             WHERE loop_id = ?1
             ORDER BY id DESC
             LIMIT 50",
        )
        .map_err(|e| format!("History query failed: {e}"))?;

    let rows = stmt
        .query_map([loop_id], |row| {
            Ok(HistoryRow {
                iteration: row.get(0)?,
                summary: row.get(1)?,
                next_step: row.get(2)?,
                verify_exit_code: row.get(3)?,
                verify_output: row.get(4)?,
                created_at: format_local_display(row.get(5)?, &tz_offset),
            })
        })
        .map_err(|e| format!("History read failed: {e}"))?;

    let mut out = Vec::new();
    for r in rows {
        out.push(r.map_err(|e| format!("History decode failed: {e}"))?);
    }
    Ok(out)
}

fn run_readonly_sql(db_path: &str, sql: &str) -> Result<(Vec<String>, Vec<Vec<String>>), String> {
    let conn = Connection::open_with_flags(
        db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .map_err(|e| format!("Failed to open SQLite DB: {e}"))?;
    let _ = conn.busy_timeout(Duration::from_secs(5));

    let mut stmt = conn.prepare(sql).map_err(|e| format!("SQL error: {e}"))?;
    let col_count = stmt.column_count();
    let cols: Vec<String> = (0..col_count)
        .map(|i| stmt.column_name(i).unwrap_or("").to_string())
        .collect();

    let mut rows_out: Vec<Vec<String>> = Vec::new();
    let mut rows = stmt.query([]).map_err(|e| format!("Execute error: {e}"))?;
    while let Some(row) = rows.next().map_err(|e| format!("Row error: {e}"))? {
        let mut vals = Vec::with_capacity(col_count);
        for i in 0..col_count {
            let v = row.get_ref(i).map_err(|e| format!("Col error: {e}"))?;
            let s = match v {
                rusqlite::types::ValueRef::Null => "NULL".to_string(),
                rusqlite::types::ValueRef::Integer(n) => n.to_string(),
                rusqlite::types::ValueRef::Real(f) => f.to_string(),
                rusqlite::types::ValueRef::Text(b) => String::from_utf8_lossy(b).to_string(),
                rusqlite::types::ValueRef::Blob(b) => format!("<blob {} bytes>", b.len()),
            };
            vals.push(s);
        }
        rows_out.push(vals);
        if rows_out.len() >= 200 {
            break;
        }
    }
    Ok((cols, rows_out))
}

fn sqlite_wake_loop(db_path: &str, loop_id: &str) -> Result<(), String> {
    let conn = Connection::open(db_path).map_err(|e| format!("Open DB failed: {e}"))?;
    let _ = conn.busy_timeout(Duration::from_secs(5));
    let now_iso = local_now_iso(&conn);
    let changed = conn
        .execute(
            "UPDATE loops SET sleep_until = '', locked_until = '', updated_at = ?1 WHERE id = ?2",
            rusqlite::params![now_iso, loop_id],
        )
        .map_err(|e| format!("Update failed: {e}"))?;
    if changed == 0 {
        return Err(format!("Loop '{loop_id}' not found"));
    }
    Ok(())
}

fn sqlite_stop_loop(db_path: &str, loop_id: &str) -> Result<(), String> {
    let conn = Connection::open(db_path).map_err(|e| format!("Open DB failed: {e}"))?;
    let _ = conn.busy_timeout(Duration::from_secs(5));
    let now_iso = local_now_iso(&conn);
    let changed = conn
        .execute(
            "UPDATE loops SET status = 'STOPPED', stop_reason = 'Stopped from Loop Viewer', sleep_until = '', locked_until = '', updated_at = ?1 WHERE id = ?2",
            rusqlite::params![now_iso, loop_id],
        )
        .map_err(|e| format!("Stop failed: {e}"))?;
    if changed == 0 {
        return Err(format!("Loop '{loop_id}' not found"));
    }
    Ok(())
}

impl LoopViewerApp {
    fn refresh(&mut self) {
        self.last_refresh = Instant::now();
        match load_sqlite_loops(&self.db_path) {
            Ok(list) => {
                self.status_msg = format!("Loaded {} loop(s).", list.len());
                self.loops = list;
                if self.selected_id.is_none() {
                    self.selected_id = self.loops.first().map(|l| l.id.clone());
                } else if let Some(ref sid) = self.selected_id {
                    if !self.loops.iter().any(|l| &l.id == sid) {
                        self.selected_id = self.loops.first().map(|l| l.id.clone());
                    }
                }
                self.refresh_history();
            }
            Err(err) => {
                self.status_msg = err;
                self.loops.clear();
                self.history.clear();
            }
        }
    }

    fn refresh_history(&mut self) {
        self.history.clear();
        if let Some(ref sid) = self.selected_id {
            if let Ok(rows) = load_sqlite_history(&self.db_path, sid) {
                self.history = rows;
            }
        }
    }

    fn execute_sql(&mut self) {
        self.sql_error.clear();
        match run_readonly_sql(&self.db_path, &self.sql_input) {
            Ok((cols, rows)) => {
                self.sql_columns = cols;
                self.sql_rows = rows;
            }
            Err(e) => {
                self.sql_error = e;
                self.sql_columns.clear();
                self.sql_rows.clear();
            }
        }
    }
}

fn status_color(status: &str) -> egui::Color32 {
    match status {
        "ACTIVE" => egui::Color32::from_rgb(126, 231, 135),
        "SLEEPING" | "BUSY" => egui::Color32::from_rgb(251, 191, 36),
        "DONE" => egui::Color32::from_rgb(96, 165, 250),
        "STOPPED" | "MAX_ITERATIONS" => egui::Color32::from_rgb(248, 113, 113),
        _ => egui::Color32::LIGHT_GRAY,
    }
}

impl eframe::App for LoopViewerApp {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        if self.auto_refresh && self.last_refresh.elapsed() >= Duration::from_secs(5) {
            self.refresh();
        }
        if self.auto_refresh {
            ctx.request_repaint_after(Duration::from_secs(1));
        }

        egui::TopBottomPanel::top("top_bar").show(ctx, |ui| {
            ui.add_space(4.0);
            ui.horizontal(|ui| {
                ui.heading("Loop DB Viewer");
                ui.separator();
                if ui.button("Refresh").clicked() {
                    self.refresh();
                }
                ui.checkbox(&mut self.auto_refresh, "Auto (5s)");
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    ui.label(egui::RichText::new(&self.status_msg).weak());
                });
            });
            ui.horizontal(|ui| {
                ui.label("DB Path:");
                let resp = ui.add(
                    egui::TextEdit::singleline(&mut self.db_path)
                        .desired_width(ui.available_width() - 70.0),
                );
                if resp.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter)) {
                    self.refresh();
                }
                if ui.button("Load").clicked() {
                    self.refresh();
                }
            });
            ui.add_space(4.0);
        });

        egui::SidePanel::left("loop_list")
            .resizable(true)
            .default_width(300.0)
            .show(ctx, |ui| {
                ui.add_space(4.0);
                ui.horizontal(|ui| {
                    ui.label("Filter:");
                    ui.add(
                        egui::TextEdit::singleline(&mut self.search_query)
                            .hint_text("title / id / goal")
                            .desired_width(140.0),
                    );
                    egui::ComboBox::from_id_salt("status_filter")
                        .selected_text(&self.status_filter)
                        .width(85.0)
                        .show_ui(ui, |ui| {
                            for st in ["ALL", "ACTIVE", "SLEEPING", "BUSY", "DONE", "STOPPED", "MAX_ITERATIONS"] {
                                ui.selectable_value(&mut self.status_filter, st.to_string(), st);
                            }
                        });
                });
                ui.separator();

                let q = self.search_query.to_lowercase();
                let mut newly_selected: Option<String> = None;

                egui::ScrollArea::vertical().show(ui, |ui| {
                    for lp in &self.loops {
                        if self.status_filter != "ALL" && lp.status != self.status_filter {
                            continue;
                        }
                        if !q.is_empty()
                            && !lp.title.to_lowercase().contains(&q)
                            && !lp.id.to_lowercase().contains(&q)
                            && !lp.goal.to_lowercase().contains(&q)
                        {
                            continue;
                        }

                        let selected = self.selected_id.as_deref() == Some(lp.id.as_str());
                        let iter_label = if lp.max_iterations > 0 {
                            format!("{}/{}", lp.iteration, lp.max_iterations)
                        } else {
                            format!("{} (open)", lp.iteration)
                        };
                        let title = if lp.title.is_empty() {
                            lp.id.as_str()
                        } else {
                            lp.title.as_str()
                        };

                        let resp = ui.selectable_label(
                            selected,
                            egui::RichText::new(format!("[{}] {}", lp.status, title))
                                .color(status_color(&lp.status))
                                .strong(),
                        );
                        ui.label(
                            egui::RichText::new(format!(
                                "  {} · {} · iter {}",
                                lp.id, lp.mode, iter_label
                            ))
                            .small()
                            .weak(),
                        );
                        if !lp.sleep_until.is_empty() {
                            ui.label(
                                egui::RichText::new(format!("  sleep_until: {}", lp.sleep_until))
                                    .small()
                                    .color(egui::Color32::from_rgb(251, 191, 36)),
                            );
                        }
                        ui.add_space(4.0);
                        if resp.clicked() {
                            newly_selected = Some(lp.id.clone());
                        }
                    }
                });

                if let Some(id) = newly_selected {
                    self.selected_id = Some(id);
                    self.refresh_history();
                }
            });

        egui::CentralPanel::default().show(ctx, |ui| {
            ui.horizontal(|ui| {
                ui.selectable_value(&mut self.detail_tab, DetailTab::Overview, "Overview");
                ui.selectable_value(
                    &mut self.detail_tab,
                    DetailTab::History,
                    format!("History ({})", self.history.len()),
                );
                ui.selectable_value(&mut self.detail_tab, DetailTab::SqlQuery, "SQL Query");
            });
            ui.separator();

            match self.detail_tab {
                DetailTab::SqlQuery => {
                    ui.label("Read-only SQL query against loops.db (max 200 rows):");
                    ui.add(
                        egui::TextEdit::multiline(&mut self.sql_input)
                            .code_editor()
                            .desired_rows(5)
                            .desired_width(f32::INFINITY),
                    );
                    ui.horizontal(|ui| {
                        if ui.button("Run Query").clicked() {
                            self.execute_sql();
                        }
                        if ui.button("Preset: Active Loops").clicked() {
                            self.sql_input = "SELECT id, title, status, iteration, sleep_until, locked_until, updated_at\nFROM loops\nWHERE status = 'ACTIVE'\nORDER BY datetime(updated_at) DESC;".to_string();
                            self.execute_sql();
                        }
                        if ui.button("Preset: Recent History").clicked() {
                            self.sql_input = "SELECT loop_id, iteration, summary, created_at\nFROM loop_history\nORDER BY id DESC\nLIMIT 25;".to_string();
                            self.execute_sql();
                        }
                    });
                    if !self.sql_error.is_empty() {
                        ui.colored_label(egui::Color32::LIGHT_RED, &self.sql_error);
                    }
                    ui.separator();
                    egui::ScrollArea::both().show(ui, |ui| {
                        if !self.sql_columns.is_empty() {
                            egui::Grid::new("sql_results")
                                .striped(true)
                                .min_col_width(80.0)
                                .show(ui, |ui| {
                                    for c in &self.sql_columns {
                                        ui.strong(c);
                                    }
                                    ui.end_row();
                                    for row in &self.sql_rows {
                                        for cell in row {
                                            ui.label(cell);
                                        }
                                        ui.end_row();
                                    }
                                });
                        }
                    });
                }
                DetailTab::History => {
                    egui::ScrollArea::vertical().show(ui, |ui| {
                        if self.history.is_empty() {
                            ui.label("No history rows for this loop.");
                        }
                        for h in &self.history {
                            egui::Frame::group(ui.style()).show(ui, |ui| {
                                ui.horizontal(|ui| {
                                    ui.strong(format!("Iteration #{}", h.iteration));
                                    ui.label(egui::RichText::new(&h.created_at).weak());
                                    if let Some(code) = h.verify_exit_code {
                                        ui.label(format!("verify_exit: {code}"));
                                    }
                                });
                                if !h.summary.is_empty() {
                                    ui.label(format!("Summary: {}", h.summary));
                                }
                                if !h.next_step.is_empty() {
                                    ui.label(
                                        egui::RichText::new(format!("Next: {}", h.next_step))
                                            .weak(),
                                    );
                                }
                                if !h.verify_output.is_empty() {
                                    ui.collapsing("Verify Output", |ui| {
                                        ui.monospace(&h.verify_output);
                                    });
                                }
                            });
                            ui.add_space(4.0);
                        }
                    });
                }
                DetailTab::Overview => {
                    let selected = self
                        .selected_id
                        .as_deref()
                        .and_then(|id| self.loops.iter().find(|l| l.id == id))
                        .cloned();

                    let Some(lp) = selected else {
                        ui.label("Select a loop on the left to inspect its state.");
                        return;
                    };

                    let mut action_wake = false;
                    let mut action_stop = false;

                    ui.horizontal(|ui| {
                        ui.heading(if lp.title.is_empty() {
                            &lp.id
                        } else {
                            &lp.title
                        });
                        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                            if matches!(lp.status.as_str(), "ACTIVE" | "SLEEPING" | "BUSY") {
                                if ui.button("Stop This Loop").clicked() {
                                    action_stop = true;
                                }
                                if (!lp.sleep_until.is_empty() || !lp.locked_until.is_empty())
                                    && ui.button("Clear Sleep/Lease").clicked()
                                {
                                    action_wake = true;
                                }
                            }
                        });
                    });

                    ui.horizontal_wrapped(|ui| {
                        ui.colored_label(status_color(&lp.status), format!("Status: {}", lp.status));
                        ui.separator();
                        ui.label(format!("ID: {}", lp.id));
                        ui.separator();
                        ui.label(format!("Mode: {}", lp.mode));
                        ui.separator();
                        ui.label(format!("Iteration: {}/{}", lp.iteration, lp.max_iterations));
                        ui.separator();
                        ui.label(format!("Updated: {}", lp.updated_at));
                    });

                    if !lp.sleep_until.is_empty() || !lp.locked_until.is_empty() {
                        ui.horizontal_wrapped(|ui| {
                            if !lp.sleep_until.is_empty() {
                                ui.colored_label(
                                    egui::Color32::from_rgb(251, 191, 36),
                                    format!("Sleep Until: {}", lp.sleep_until),
                                );
                            }
                            if !lp.locked_until.is_empty() {
                                ui.colored_label(
                                    egui::Color32::from_rgb(251, 191, 36),
                                    format!("Locked Until: {}", lp.locked_until),
                                );
                            }
                        });
                    }

                    if !lp.cwd.is_empty() {
                        ui.label(egui::RichText::new(format!("CWD: {}", lp.cwd)).small().weak());
                    }
                    if !lp.stop_reason.is_empty() {
                        ui.colored_label(
                            egui::Color32::LIGHT_RED,
                            format!("Stop Reason: {}", lp.stop_reason),
                        );
                    }
                    ui.separator();

                    egui::ScrollArea::vertical().show(ui, |ui| {
                        if !lp.goal.is_empty() {
                            ui.strong("Goal");
                            ui.label(&lp.goal);
                            ui.add_space(6.0);
                        }
                        if !lp.instructions.is_empty() {
                            ui.strong("Instructions");
                            ui.label(&lp.instructions);
                            ui.add_space(6.0);
                        }
                        if !lp.criteria.is_empty() {
                            ui.strong("Criteria");
                            for c in &lp.criteria {
                                let mark = if c.done { "[x]" } else { "[ ]" };
                                ui.label(format!("{mark} {}", c.text));
                            }
                            ui.add_space(6.0);
                        }
                        if !lp.last_summary.is_empty() {
                            ui.strong("Last Summary");
                            ui.label(&lp.last_summary);
                            ui.add_space(6.0);
                        }
                        if !lp.next_step.is_empty() {
                            ui.strong("Next Step");
                            ui.label(&lp.next_step);
                            ui.add_space(6.0);
                        }
                        if !lp.scratchpad.is_empty() {
                            ui.strong("Scratchpad");
                            let mut sp = lp.scratchpad.clone();
                            ui.add(
                                egui::TextEdit::multiline(&mut sp)
                                    .code_editor()
                                    .desired_rows(12)
                                    .desired_width(f32::INFINITY),
                            );
                        }
                    });

                    if action_wake {
                        match sqlite_wake_loop(&self.db_path, &lp.id) {
                            Ok(()) => {
                                self.status_msg = format!("Cleared sleep/lease on {}", lp.id);
                                self.refresh();
                            }
                            Err(e) => self.status_msg = e,
                        }
                    }
                    if action_stop {
                        match sqlite_stop_loop(&self.db_path, &lp.id) {
                            Ok(()) => {
                                self.status_msg = format!("Stopped {}", lp.id);
                                self.refresh();
                            }
                            Err(e) => self.status_msg = e,
                        }
                    }
                }
            }
        });
    }
}

fn main() -> eframe::Result<()> {
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([1080.0, 680.0])
            .with_min_inner_size([720.0, 480.0]),
        ..Default::default()
    };
    eframe::run_native(
        "Loop DB Viewer",
        options,
        Box::new(|_cc| Ok(Box::new(LoopViewerApp::default()))),
    )
}
