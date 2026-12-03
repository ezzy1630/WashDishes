/** @typedef {Awaited<ReturnType<import('./api.js').getWeek>>} Week */
/** @typedef {Week['visits'][number]} Visit */
/** @typedef {Visit['claims'][number]} Claim */
/** @typedef {{start:number,end:number,at:number,seconds:number,thumbnail_url:string}} PresenceMoment */
/** @typedef {{location:string,moments:PresenceMoment[]}} DishPresence */
/** @typedef {'evidence'|'firsthand'} NamingBasis */
/** @typedef {{dish_id: string|number, resident_id: number|null, basis:NamingBasis}} SplitItem */
/** @typedef {[number,number,number,number]} InvestigationBox */
/** @typedef {Awaited<ReturnType<import('./api.js').getMe>>} Me */
/** @typedef {{me:Me|null,data:Week|null,offline:boolean,lastLoaded:number,selected:string,skipped:Set<string|number>,showWeak:boolean,pending:Set<string|number>,feedbackVisit:Visit|null,working:boolean,loading:boolean}} State */
/** @typedef {{root:HTMLDivElement,state:State,href:(path:string)=>string,navigate:(path:string,direction?:'push'|'pop'|'tab',replace?:boolean)=>void,link:(path:string,attrs:Record<string,unknown>,...children:(Node|string|null|false)[])=>HTMLAnchorElement,signOut:()=>Promise<void>,render:()=>void,refresh:(initial?:boolean)=>Promise<void>,focusHeading:()=>void,mutate:(visit:Visit,action:'name'|'split'|'dispute'|'settle'|'verdict',body:unknown,message:string)=>Promise<boolean>,enter:()=>Promise<void>}} ScreenContext */
export {};
