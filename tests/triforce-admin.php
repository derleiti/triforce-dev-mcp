<?php
// Offline contract test. Run with php tests/triforce-admin.php.
define('ABSPATH', __DIR__);
define('DAY_IN_SECONDS', 86400);
$routes = [];
$transients = [];
$admin = (object) ['ID'=>7, 'roles'=>['administrator'], 'user_email'=>'other@example.org'];
function add_action($name, $handler) { if ($name === 'rest_api_init') $handler(); }
function register_rest_route($namespace, $path, $spec) { global $routes; $routes[$path] = $spec['callback']; }
function user_can($user,$cap) { return $cap === 'manage_options'; }
function get_userdata($id) { global $admin; return $id === $admin->ID ? $admin : false; }
function set_transient($key,$data,$ttl) { global $transients; $transients[$key] = $data; return true; }
function get_transient($key) { global $transients; return $transients[$key] ?? false; }
function delete_transient($key) { global $transients; unset($transients[$key]); return true; }
class WP_REST_Request {
    function __construct(public $data) {}
    function get_json_params() { return $this->data; }
}
class WP_REST_Response { function __construct(public $data, $status, $headers) {} }
class WP_Error {}
require __DIR__.'/../docker/wordpress/html/wp-content/mu-plugins/triforce-owner.php';
function check_result($value) { if (!$value) throw new Exception("WP contract failed"); }
$proof = bin2hex(random_bytes(32));
$key = 'tf_owner_'.hash('sha256',$proof);
set_transient($key, ['state',7],60);
$request = new WP_REST_Request(['proof'=>$proof]);
$result = $routes['/exchange']($request);
check_result($result->data['uid'] === 7 && $result->data['email'] === 'other@example.org');
check_result($routes['/exchange']($request) instanceof WP_Error);
$check = new WP_REST_Request(['ticket'=>$result->data['ticket']]);
check_result($routes['/check']($check)->data['uid'] === 7);
$admin->roles = ['editor'];
check_result($routes['/check']($check) instanceof WP_Error);
set_transient($key, ['state',7],60);
check_result($routes['/exchange']($request) instanceof WP_Error);
$admin->roles = ['administrator'];
check_result($routes['/check']($check) instanceof WP_Error);
echo "WordPress role, exchange, replay and removal checks passed\n";
