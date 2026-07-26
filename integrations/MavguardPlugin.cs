/*
 * Mission Planner Plugin for Mavguard ownership control.
 *
 * Install:
 *   Copy MavguardPlugin.cs to Mission Planner's plugin directory:
 *     Windows: %LOCALAPPDATA%\Mission Planner\plugins\
 *     Linux:   ~/.local/share/Mission Planner/plugins/
 *   Restart Mission Planner — the plugin auto-loads.
 *
 * Adds a "Mavguard" tab in the Flight Data screen with:
 *   - Connection to mavguard control channel (TCP :5790)
 *   - Ownership status display
 *   - Claim / Release / Request / Force buttons
 *   - Connected client list
 *   - Event log
 */

using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using MissionPlanner;
using MissionPlanner.Plugin;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

namespace MavguardPlugin
{
    public class MavguardPlugin : MissionPlanner.Plugin.Plugin
    {
        public override string Name => "Mavguard";
        public override string Version => "1.0";
        public override string Author => "Mavguard";

        private TabPage _tab;
        private TextBox _txtHost;
        private TextBox _txtPort;
        private TextBox _txtName;
        private Button _btnConnect;
        private Label _lblStatus;
        private Label _lblOwner;
        private Button _btnClaim;
        private Button _btnRelease;
        private Button _btnRequest;
        private Button _btnForce;
        private ListView _lvClients;
        private TextBox _txtLog;

        private TcpClient _client;
        private NetworkStream _stream;
        private StreamReader _reader;
        private Thread _readerThread;
        private volatile bool _connected;
        private string _clientId;

        public override bool Init()
        {
            return true;
        }

        public override bool Loaded()
        {
            try
            {
                var flightData = Host?.FDGMapControl?.Parent;
                if (flightData == null) return false;

                var tabControl = FindTabControl(flightData);
                if (tabControl == null) return false;

                _tab = new TabPage("Mavguard");
                BuildUI(_tab);
                tabControl.TabPages.Add(_tab);
            }
            catch (Exception ex)
            {
                Host?.comPort?.BaseStream?.Write(
                    Encoding.ASCII.GetBytes($"Mavguard plugin load error: {ex.Message}"), 0, 0);
            }

            return true;
        }

        public override bool Exit()
        {
            Disconnect();
            return true;
        }

        private TabControl FindTabControl(Control parent)
        {
            foreach (Control c in parent.Controls)
            {
                if (c is TabControl tc) return tc;
                var found = FindTabControl(c);
                if (found != null) return found;
            }
            return null;
        }

        private void BuildUI(TabPage tab)
        {
            tab.BackColor = Color.FromArgb(30, 30, 36);
            tab.ForeColor = Color.FromArgb(220, 220, 230);

            var mainPanel = new TableLayoutPanel
            {
                Dock = DockStyle.Fill,
                ColumnCount = 2,
                RowCount = 1,
                Padding = new Padding(8)
            };
            mainPanel.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50));
            mainPanel.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50));

            // Left panel: connection + ownership
            var leftPanel = new FlowLayoutPanel
            {
                FlowDirection = FlowDirection.TopDown,
                Dock = DockStyle.Fill,
                WrapContents = false,
                AutoScroll = true,
                Padding = new Padding(4)
            };

            // Connection group
            var grpConn = CreateGroup("Connection");
            var connPanel = new FlowLayoutPanel { FlowDirection = FlowDirection.TopDown, AutoSize = true, WrapContents = false };

            var hostRow = new FlowLayoutPanel { FlowDirection = FlowDirection.LeftToRight, AutoSize = true };
            hostRow.Controls.Add(CreateLabel("Host:"));
            _txtHost = CreateTextBox("127.0.0.1", 120);
            hostRow.Controls.Add(_txtHost);
            hostRow.Controls.Add(CreateLabel("Port:"));
            _txtPort = CreateTextBox("5790", 50);
            hostRow.Controls.Add(_txtPort);
            connPanel.Controls.Add(hostRow);

            var nameRow = new FlowLayoutPanel { FlowDirection = FlowDirection.LeftToRight, AutoSize = true };
            nameRow.Controls.Add(CreateLabel("Name:"));
            _txtName = CreateTextBox("MissionPlanner", 120);
            nameRow.Controls.Add(_txtName);
            connPanel.Controls.Add(nameRow);

            _btnConnect = CreateButton("Connect", Color.FromArgb(59, 130, 246));
            _btnConnect.Click += (s, e) => ToggleConnection();
            connPanel.Controls.Add(_btnConnect);

            grpConn.Controls.Add(connPanel);
            leftPanel.Controls.Add(grpConn);

            // Ownership group
            var grpOwn = CreateGroup("Ownership");
            var ownPanel = new FlowLayoutPanel { FlowDirection = FlowDirection.TopDown, AutoSize = true, WrapContents = false };

            _lblStatus = new Label
            {
                Text = "UNOWNED",
                Font = new Font("Segoe UI", 16, FontStyle.Bold),
                ForeColor = Color.FromArgb(100, 116, 139),
                AutoSize = true,
                Padding = new Padding(0, 4, 0, 0)
            };
            ownPanel.Controls.Add(_lblStatus);

            _lblOwner = new Label
            {
                Text = "No owner",
                Font = new Font("Segoe UI", 9),
                ForeColor = Color.FromArgb(148, 163, 184),
                AutoSize = true
            };
            ownPanel.Controls.Add(_lblOwner);

            var btnRow = new FlowLayoutPanel { FlowDirection = FlowDirection.LeftToRight, AutoSize = true, Padding = new Padding(0, 8, 0, 0) };
            _btnClaim = CreateButton("Claim", Color.FromArgb(59, 130, 246));
            _btnClaim.Click += (s, e) => SendOp("claim");
            _btnClaim.Enabled = false;
            btnRow.Controls.Add(_btnClaim);

            _btnRelease = CreateButton("Release", Color.FromArgb(100, 116, 139));
            _btnRelease.Click += (s, e) => SendOp("release");
            _btnRelease.Enabled = false;
            btnRow.Controls.Add(_btnRelease);

            _btnRequest = CreateButton("Request", Color.FromArgb(100, 116, 139));
            _btnRequest.Click += (s, e) => SendOp("request");
            _btnRequest.Enabled = false;
            btnRow.Controls.Add(_btnRequest);

            _btnForce = CreateButton("Force", Color.FromArgb(239, 68, 68));
            _btnForce.Click += (s, e) => SendJson(new { op = "force_claim", priority = 10 });
            _btnForce.Enabled = false;
            btnRow.Controls.Add(_btnForce);

            ownPanel.Controls.Add(btnRow);
            grpOwn.Controls.Add(ownPanel);
            leftPanel.Controls.Add(grpOwn);

            mainPanel.Controls.Add(leftPanel, 0, 0);

            // Right panel: clients + log
            var rightPanel = new FlowLayoutPanel
            {
                FlowDirection = FlowDirection.TopDown,
                Dock = DockStyle.Fill,
                WrapContents = false,
                AutoScroll = true,
                Padding = new Padding(4)
            };

            // Clients
            var grpClients = CreateGroup("Connected Clients");
            _lvClients = new ListView
            {
                View = View.Details,
                FullRowSelect = true,
                BackColor = Color.FromArgb(20, 24, 34),
                ForeColor = Color.FromArgb(220, 220, 230),
                Width = 300,
                Height = 120,
                HeaderStyle = ColumnHeaderStyle.Nonclickable
            };
            _lvClients.Columns.Add("Client", 100);
            _lvClients.Columns.Add("Role", 70);
            _lvClients.Columns.Add("Name", 120);
            grpClients.Controls.Add(_lvClients);
            rightPanel.Controls.Add(grpClients);

            // Event log
            var grpLog = CreateGroup("Events");
            _txtLog = new TextBox
            {
                Multiline = true,
                ReadOnly = true,
                ScrollBars = ScrollBars.Vertical,
                BackColor = Color.FromArgb(10, 14, 23),
                ForeColor = Color.FromArgb(148, 163, 184),
                Font = new Font("Consolas", 9),
                Width = 300,
                Height = 200,
                BorderStyle = BorderStyle.FixedSingle
            };
            grpLog.Controls.Add(_txtLog);
            rightPanel.Controls.Add(grpLog);

            mainPanel.Controls.Add(rightPanel, 1, 0);
            tab.Controls.Add(mainPanel);
        }

        private GroupBox CreateGroup(string title)
        {
            return new GroupBox
            {
                Text = title,
                ForeColor = Color.FromArgb(148, 163, 184),
                Font = new Font("Segoe UI", 9, FontStyle.Bold),
                AutoSize = true,
                Padding = new Padding(8)
            };
        }

        private Label CreateLabel(string text)
        {
            return new Label { Text = text, AutoSize = true, Padding = new Padding(0, 4, 4, 0) };
        }

        private TextBox CreateTextBox(string defaultText, int width)
        {
            return new TextBox
            {
                Text = defaultText,
                Width = width,
                BackColor = Color.FromArgb(20, 24, 34),
                ForeColor = Color.FromArgb(220, 220, 230),
                BorderStyle = BorderStyle.FixedSingle
            };
        }

        private Button CreateButton(string text, Color color)
        {
            return new Button
            {
                Text = text,
                FlatStyle = FlatStyle.Flat,
                BackColor = color,
                ForeColor = Color.White,
                Width = 70,
                Height = 28,
                Font = new Font("Segoe UI", 9, FontStyle.Bold),
                Cursor = Cursors.Hand
            };
        }

        private void ToggleConnection()
        {
            if (_connected) { Disconnect(); return; }

            try
            {
                _client = new TcpClient();
                _client.Connect(_txtHost.Text, int.Parse(_txtPort.Text));
                _stream = _client.GetStream();
                _reader = new StreamReader(_stream, Encoding.UTF8);
                _connected = true;

                _btnConnect.Text = "Disconnect";
                _btnConnect.BackColor = Color.FromArgb(239, 68, 68);
                EnableButtons(true);

                _clientId = $"mp-{Environment.MachineName}-{DateTime.Now.Ticks % 10000}";
                SendJson(new { op = "identify", client_id = _clientId, name = _txtName.Text });
                SendOp("status");

                _readerThread = new Thread(ReaderLoop) { IsBackground = true };
                _readerThread.Start();
                Log("Connected");
            }
            catch (Exception ex)
            {
                Log($"Connection failed: {ex.Message}");
            }
        }

        private void Disconnect()
        {
            _connected = false;
            try { _stream?.Close(); } catch { }
            try { _client?.Close(); } catch { }
            _client = null;
            _stream = null;
            _reader = null;

            if (_tab?.InvokeRequired == true)
            {
                _tab.Invoke((Action)(() =>
                {
                    _btnConnect.Text = "Connect";
                    _btnConnect.BackColor = Color.FromArgb(59, 130, 246);
                    EnableButtons(false);
                }));
            }
            else
            {
                _btnConnect.Text = "Connect";
                _btnConnect.BackColor = Color.FromArgb(59, 130, 246);
                EnableButtons(false);
            }
            Log("Disconnected");
        }

        private void EnableButtons(bool en)
        {
            _btnClaim.Enabled = en;
            _btnRelease.Enabled = en;
            _btnRequest.Enabled = en;
            _btnForce.Enabled = en;
        }

        private void SendOp(string op) => SendJson(new { op });

        private void SendJson(object msg)
        {
            if (_stream == null || !_connected) return;
            try
            {
                var json = JsonConvert.SerializeObject(msg) + "\n";
                var bytes = Encoding.UTF8.GetBytes(json);
                _stream.Write(bytes, 0, bytes.Length);
                _stream.Flush();
            }
            catch (Exception ex)
            {
                Log($"Send failed: {ex.Message}");
                Disconnect();
            }
        }

        private void ReaderLoop()
        {
            try
            {
                while (_connected)
                {
                    var line = _reader.ReadLine();
                    if (line == null) break;

                    try
                    {
                        var msg = JObject.Parse(line);
                        _tab.Invoke((Action)(() => HandleMessage(msg)));
                    }
                    catch (JsonReaderException) { }
                }
            }
            catch (Exception) { }

            if (_connected) Disconnect();
        }

        private void HandleMessage(JObject msg)
        {
            var op = msg.Value<string>("op") ?? "";

            if (op == "ack")
            {
                var refOp = msg.Value<string>("ref") ?? "?";
                var result = msg.Value<string>("result") ?? "?";

                if (refOp == "identify")
                    Log($"Identified as {msg.Value<string>("client_id")} ({msg.Value<string>("role")})");
                else if (refOp == "claim" && result == "ok")
                    Log("Claimed control");
                else if (refOp == "release")
                    Log("Released control");
                else
                    Log($"{refOp}: {result}");

                SendOp("status");
            }
            else if (op == "notify")
            {
                var ev = msg.Value<string>("event") ?? "";
                if (ev == "claimed") Log($"{msg.Value<string>("owner")} claimed control");
                else if (ev == "released") Log($"{msg.Value<string>("prev_owner")} released");
                else if (ev == "force_claimed") Log($"{msg.Value<string>("owner")} FORCE claimed (pri={msg.Value<int>("priority")})");
                else if (ev == "transfer_request") Log($"{msg.Value<string>("requester")} requesting control");
                else Log(ev);
                SendOp("status");
            }
            else if (op == "status")
            {
                var status = msg.Value<string>("status") ?? "unowned";
                var owner = msg.Value<string>("owner");

                if (status == "unowned")
                {
                    _lblStatus.Text = "UNOWNED";
                    _lblStatus.ForeColor = Color.FromArgb(100, 116, 139);
                    _lblOwner.Text = "No owner";
                }
                else if (owner == _clientId)
                {
                    _lblStatus.Text = "YOU OWN";
                    _lblStatus.ForeColor = Color.FromArgb(34, 197, 94);
                    _lblOwner.Text = owner;
                }
                else
                {
                    _lblStatus.Text = "OWNED";
                    _lblStatus.ForeColor = Color.FromArgb(245, 158, 11);
                    _lblOwner.Text = owner ?? "?";
                }

                var clients = msg["clients"] as JObject;
                _lvClients.Items.Clear();
                if (clients != null)
                {
                    foreach (var kvp in clients)
                    {
                        var info = kvp.Value as JObject;
                        var item = new ListViewItem(kvp.Key);
                        item.SubItems.Add(info?.Value<string>("role") ?? "?");
                        item.SubItems.Add(info?.Value<string>("name") ?? kvp.Key);
                        if (kvp.Key == owner)
                            item.ForeColor = Color.FromArgb(245, 158, 11);
                        _lvClients.Items.Add(item);
                    }
                }
            }
        }

        private void Log(string text)
        {
            var ts = DateTime.Now.ToString("HH:mm:ss");
            if (_txtLog.InvokeRequired)
            {
                _txtLog.Invoke((Action)(() =>
                {
                    _txtLog.AppendText($"[{ts}] {text}\r\n");
                }));
            }
            else
            {
                _txtLog.AppendText($"[{ts}] {text}\r\n");
            }
        }
    }
}
