// Minimal DAZ host for exercising exported DazScript guards and transactions.
const fs = require("node:fs");
const vm = require("node:vm");
const [, , script, scenario] = process.argv;
const props = [];
const links = [];

function property(name, stock = 0, raw = stock) {
    const p = {
        raw, slope: 0, links: 0, keys: 1,
        getName: () => name, getLabel: () => name, isNumeric: () => true,
        isLocked: () => false, getNumKeys: () => p.keys, getKeyTime: () => 0,
        rawValueIsDefinitionValue: () => p.raw === stock,
        getRawValue: () => p.raw, getDefaultValue: () => stock,
        getNumControllers: () => 0, getNumSlaveControllers: () => p.links + (p === dial ? links.length : 0),
        getValue: () => p.raw + p.slope * dial.raw + (p.offset || 0),
        setValue: value => { p.raw = value; },
        removeController: link => {
            if (link.getOwner() !== p) throw Error("Wrong rollback target");
            links.splice(links.indexOf(link), 1);
            p.slope = 0;
        },
    };
    props.push(p);
    return p;
}

const dial = property("Converted Shape", 0, 1);
dial.getSlaveControllerList = () => links.slice();
function modifier(name, p) {
    return {getName: () => name, getValueControl: () => p, inherits: type => type === "DzMorph"};
}
const morphs = [modifier("ConvertedShape", dial), modifier("body_bs_Navel_HD3", property("Navel", 1))];
if (scenario === "other_morph") morphs.push(modifier("Other", property("Other", 0, .4)));
if (scenario === "stock_eye") morphs.push(modifier("facs_bs_EyeLookOutLeft", property("Eye look out", .1)));
if (scenario === "already_linked") dial.links = 1;
const object = {
    getNumModifiers: () => morphs.length, getModifier: i => morphs[i], forceCacheUpdate: () => {},
    getCurrentShape: () => ({findProperty: () => property("lodlevel"),
                             getGeometry: () => ({getNumVertices: () => 25182})}),
};

function skeletonNode(name, kneeY = 0) {
    const node = {getName: () => name, getLabel: () => name};
    for (const [prefix, names] of [["Origin", "xyz"], ["End", "xyz"], ["Orient", "xyz"]]) {
        for (const axis of names) {
            const channel = prefix === "Orient" ? "Orientation" : prefix;
            const p = property(axis + channel, prefix === "Origin" && axis === "y" ? kneeY : 0);
            p.getOwner = () => node;
            node["get" + prefix + axis.toUpperCase() + "Control"] = () => p;
        }
    }
    for (const kind of ["Pos", "Rot", "Scale"]) {
        for (const axis of "XYZ") {
            const p = property(axis + kind, kind === "Scale" ? 1 : 0);
            node["get" + axis + kind + "Control"] = () => p;
        }
    }
    const scale = property("Scale", 1);
    node.getScaleControl = () => scale;
    return node;
}

const bones = [skeletonNode("l_shin", 40), skeletonNode("r_shin", 40), skeletonNode("l_eye")];
const knees = bones.slice(0, 2).map(b => b.getOriginYControl());
if (scenario === "stock_eye") bones[2].getYRotControl().offset = -3;
if (scenario === "eye_pose") bones[2].getYRotControl().raw = -3;
const figure = Object.assign(skeletonNode("Genesis9"), {
    assetUri: {filePath: scenario === "wrong_asset" ? "/not-genesis9.dsf" : "/data/Daz 3D/Genesis 9/Base/Genesis9.dsf"},
    inherits: type => type === "DzFigure", getFollowTarget: () => null,
    getObject: () => object, getAllBones: () => bones,
    findBone: name => bones.find(b => b.getName() === name),
});
if (scenario === "posed") bones[0].getXRotControl().raw = 45;
if (scenario === "animated") bones[0].getXRotControl().keys = 2;
if (scenario === "existing_rig") knees[0].raw = 38;

let adjusted = false, snapshot;
class Adjuster {
    setFigure(target) { if (target !== figure) throw Error("Wrong target"); }
    setAdjustCenterPoints() {}
    setAdjustEndPoints() {}
    setAdjustOrientation(value) { if (value) throw Error("Orientation not allowed"); }
    setAdjustFollowTarget(value) { if (value) throw Error("Follower edits not allowed"); }
    doAdjustments() {
        adjusted = true;
        for (const knee of knees) knee.raw = 20;
        return scenario !== "adjust_failure";
    }
}
class Freeze {
    setControllerNode() {}
    setControllerProperty() {}
    setPropertiesToFreeze(changes) { this.changes = changes; }
    setKeyed() {}
    setRestoreFigure() {}
    setRestoreRigging() {}
    setRestoreSelectedItems() {}
    setApplyController() {}
    doFreeze() {
        for (const p of this.changes) {
            p.slope = (p.raw - p.getDefaultValue()) * (scenario === "readback_failure" ? .75 : 1);
            p.raw = p.getDefaultValue();
            links.push({getOwner: () => p, getProperty: () => dial, inherits: type => type === "DzERCLink"});
        }
        return scenario !== "freeze_failure";
    }
}
class File {
    constructor(path) { this.path = path; }
    exists() { return fs.existsSync(this.path); }
    open() { return true; }
    write(data) { fs.writeFileSync(this.path, data, {flag: "wx"}); return data.length; }
    close() {}
}

vm.runInNewContext(fs.readFileSync(script, "utf8"), {
    Scene: {
        getNumSelectedNodes: () => scenario === "bad_selection" ? 2 : 1,
        getPrimarySelection: () => figure,
        getTime: () => 0,
    },
    UndoStack: {
        beginHold: () => { snapshot = props.map(p => p.raw); },
        canPushItems: () => !!snapshot,
        drop: () => { snapshot = null; },
        // Native ERC links survive undo on the tested Studio build.
        cancel: () => { props.forEach((p, i) => { p.raw = snapshot[i]; }); },
    },
    DzShapeRiggingAdjuster: Adjuster, DzERCFreeze: Freeze, DzFile: File,
    getScriptFileName: () => script,
    pointersAreEqual: (a, b) => a === b,
    print: () => {},
    MessageBox: {information: () => {}, warning: () => {}},
});
const reportFile = fs.readdirSync(require("node:path").dirname(script))
    .find(name => name.startsWith("Fit-review-"));
const report = JSON.parse(fs.readFileSync(require("node:path").join(require("node:path").dirname(script), reportFile)));
process.stdout.write(JSON.stringify({
    report, adjusted, dial_links: dial.getNumSlaveControllers(), dial_value: dial.getValue(),
    origins_y: knees.map(p => p.getValue()),
}));
