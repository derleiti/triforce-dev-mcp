<?php
// Offline contract test. Run with php tests/triforce-admin.php.
define('ABSPATH', __DIR__);
define('DAY_IN_SECONDS', 86400);
$routes = [];
$transients = [];
$admin = (object) ['ID'=>7, 'roles'=>['administrator'], 'user_email'=>'other@example.org', 'caps'=>[]];
function add_action($name, $handler) { if ($name === 'rest_api_init') $handler(); }
function register_rest_route($namespace, $path, $spec) { global $routes; $routes[$path] = $spec['callback']; }
function user_can($user,$cap) {
    if ($cap === 'manage_options') return in_array('administrator', (array) $user->roles, true);
    return !empty($user->caps[$cap]);
}
function get_userdata($id) { global $admin; return (int) $id === $admin->ID ? $admin : false; }
function set_transient($key,$data,$ttl) { global $transients; $transients[$key] = $data; return true; }
function get_transient($key) { global $transients; $v = $transients[$key] ?? false; return is_int($v) ? (string) $v : $v; } // Redis scalar round-trip
function delete_transient($key) { global $transients; unset($transients[$key]); return true; }
class WP_REST_Request {
    function __construct(public $data) {}
    function get_json_params() { return $this->data; }
}
class WP_REST_Response { function __construct(public $data, $status, $headers=[]) {} }
class WP_Error {}
class TicketDB {
    public $prefix = 'wp_';
    public $last_error = '';
    public $rows = [];
    public $db;
    function __construct() {
        if (getenv('TF_WP_DISPOSABLE_SOCKET')) {
            $this->db = new mysqli('localhost', 'root', '', 'tf_test', 0, getenv('TF_WP_DISPOSABLE_SOCKET'));
        }
    }
    function prepare($sql, $hash) { return [$sql, $hash]; }
    function get_row($args) {
        [$sql, $hash] = $args;
        if ($this->db) return $this->db->execute_query(str_replace('%s','?',$sql), [$hash])->fetch_object();
        return $this->rows[$hash] ?? null;
    }
    function insert($table, $data, $formats) {
        if ($this->db) return $this->db->execute_query("INSERT INTO `$table` (ticket_hash,uid,expires) VALUES (?,?,?)",array_values($data));
        $this->rows[$data['ticket_hash']] = (object) $data;
        return true;
    }
    function delete($table, $data, $formats) {
        if ($this->db) return $this->db->execute_query("DELETE FROM `$table` WHERE ticket_hash=?",array_values($data));
        unset($this->rows[$data['ticket_hash']]);
    }
}
$wpdb = new TicketDB();
require __DIR__.'/../docker/wordpress/html/wp-content/mu-plugins/triforce-owner.php';
function check_result($value) { if (!$value) throw new Exception("WP contract failed"); }
$proof = bin2hex(random_bytes(32));
$key = 'tf_owner_'.hash('sha256',$proof);
set_transient($key, ['state',7],60);
$request = new WP_REST_Request(['proof'=>$proof]);
$result = $routes['/exchange']($request);
check_result($result->data['uid'] === 7 && $result->data['email'] === 'other@example.org' && $result->data['role'] === 'superadmin');
check_result($routes['/exchange']($request) instanceof WP_Error);
$transients = []; // A cache flush must not invalidate the durable ticket.
$check = new WP_REST_Request(['ticket'=>$result->data['ticket']]);
check_result($routes['/check']($check)->data['uid'] === 7 && $routes['/check']($check)->data['role'] === 'superadmin');
$admin->roles = ['editor'];
check_result($routes['/check']($check) instanceof WP_Error);
set_transient($key, ['state',7],60);
check_result($routes['/exchange']($request) instanceof WP_Error);
$admin->roles = ['administrator'];
check_result($routes['/check']($check) instanceof WP_Error);
echo "WordPress role, exchange, replay and removal checks passed\n";

function wp_get_current_user() { global $admin; return $admin; }
$raw = '{"keys":{"gemini_api_key":"example"}}';
$vault = $routes['/vault-check'];
$proof = triforce_vault_proof('PUT', $raw);
$binding = hash('sha256', "PUT\n" . $raw);
$req = new WP_REST_Request(['proof'=>$proof, 'binding'=>$binding]);
check_result($routes['/exchange']($req) instanceof WP_Error);
check_result($vault($req)->data['uid'] === 7);
check_result($vault($req) instanceof WP_Error);
$req->data['proof'] = triforce_vault_proof('GET', '');
check_result($vault($req) instanceof WP_Error);
$req->data['proof'] = triforce_vault_proof('PUT', $raw);
$admin->roles = ['editor'];
check_result($vault($req) instanceof WP_Error);
check_result(triforce_vault_proof('PUT', $raw) === '');
echo "WordPress vault binding, replay, scope and removal checks passed\n";

$admin->roles = ['editor'];
$admin->caps = [];
check_result(triforce_dev_role($admin) === '');
$admin->caps = ['triforce_contributor' => true];
check_result(triforce_dev_role($admin) === 'admin');
$proof = bin2hex(random_bytes(32));
$key = 'tf_owner_'.hash('sha256',$proof);
set_transient($key, ['state',7],60);
$request = new WP_REST_Request(['proof'=>$proof]);
$result = $routes['/exchange']($request);
check_result($result->data['role'] === 'admin' && $result->data['uid'] === 7);
$transients = []; // A cache flush must not invalidate the durable ticket.
$check = new WP_REST_Request(['ticket'=>$result->data['ticket']]);
check_result($routes['/check']($check)->data['role'] === 'admin');
$admin->caps = ['triforce_admin' => true];
check_result(triforce_dev_role($admin) === 'admin');
check_result(triforce_vault_proof('GET', '') === '');
$admin->caps = [];
check_result($routes['/check']($check) instanceof WP_Error);
$admin->roles = ['administrator'];
$admin->caps = ['triforce_contributor' => true];
check_result(triforce_dev_role($admin) === 'superadmin');
echo "WordPress contributor capability checks passed\n";
