const net = require('net');
const listen = net.Server.prototype.listen;
net.Server.prototype.listen = function (port, ...args) {
    if (typeof port === 'number') {
        return listen.call(this, port, '127.0.0.1', ...args);
    }
    if (port && typeof port.port === 'number' && !port.host) {
        return listen.call(this, { ...port, host: '127.0.0.1' }, ...args);
    }
    return listen.call(this, port, ...args);
};
